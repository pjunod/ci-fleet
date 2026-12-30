"""ci-fleet-notifier: tells registered phones and tablets what needs a person.

A process of its own beside the collector (docs/mobile/PLAN.md D6). Every
few seconds it reads, over loopback with its own credential:

- ``GET /api/attention``: what needs a person (cifleet/attention.py). An item
  with ``notify: true`` is pushed, once per device, with the title, body and
  targets the item's ``push`` carries. When the item is gone, one silent update
  replaces the notification.
- ``GET /api/notifier/devices``: the push tokens, and the actions a device
  asked to hear the end of, each as the collector words it now. A watched
  action updates its Live Activity while in flight and, once confirmed or
  ended, ends it and sends one notification.

It decides nothing about the fleet and can change nothing on it: a
notification only opens a screen. ``plan`` is pure; the ledger
(``Ledger``, SQLite) records what was sent to whom so nothing is sent twice,
and every delivery outcome, which the collector is told
(``POST /api/notifier/report``) with a heartbeat, in reports sized in bytes
to stay inside the collector's bound for that route. A token the push
service calls dead is reported as dead and the collector drops it; the
ledger remembers which token an outcome was for, so a device that registers
again is sent to again.

A service that cannot be used is the notifier's reported status for it, and
the collector shows "push is not delivering" as an attention item. There are
two kinds. What the configuration or the host lacks (no key, a key that
cannot be read, ``curl`` without HTTP/2, no ``openssl``) is found at start
and stands until the notifier is restarted with it put right. What a service
answers while running (a rejected key, HTTP/1.1 from a proxy, a signature
``openssl`` could not make) holds deliveries to that service back for a
pause that doubles up to fifteen minutes, then they are tried again; what
was held back stays due and is not counted as failed. Nothing falls back to
another transport.

Standard library only. APNs needs HTTP/2 and ES256, FCM an RS256 OAuth
assertion: requests go through ``curl`` and signatures through ``openssl``,
as subprocesses. Tokens, headers and bodies are given to ``curl`` on its
standard input (``--config -``) and a key embedded in a file reaches
``openssl`` through a pipe; no secret is ever a command-line argument.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .attention import SOURCE
from .devices import DETAIL_CHARS, REPORT_ROWS, clip

VERSION = "1"
INTERVAL = 10
MAX_ATTEMPTS = 5            # deliveries of one message to one device before it is left as failed
RETRY_BASE = 30             # seconds before the second attempt; doubles after each
ALERT_TTL = 3600            # an alert not delivered within the hour is not worth delivering
ACTIVITY_LINGER = 900       # an ended Live Activity stays on the lock screen this long
UNAVAILABLE_BASE = 60       # seconds a service that refused the notifier itself is left alone; doubles after each
UNAVAILABLE_MAX = 900
REPORT_BYTES = 48_000       # one report's JSON; under the collector's bound for the route (devices.REPORT_MAX_BODY)
REPORT_BATCHES = 16         # reports a pass, so a backlog drains without one pass running away
HELPER_SECONDS = 40         # a curl or openssl that has not ended by then is stopped
LEDGER_DAYS = 14
LOG_ROWS = 2000
APNS_HOSTS = {"production": "api.push.apple.com", "development": "api.sandbox.push.apple.com"}
APNS_DEAD = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_TOKEN_URL = "https://oauth2.googleapis.com/token"
CATEGORY_PREFIX = "cifleet."   # the iOS notification categories (mobile/ios/CIFleetKit/Push/PushContent.swift)


# -- what to send ---------------------------------------------------------------

@dataclass(frozen=True)
class Send:
    """One message for one device. ``subject`` and ``device_id`` are its ledger key; ``phase`` and
    ``digest`` are what the ledger remembers so the same thing is not sent again."""
    device: dict
    channel: str            # alert | activity
    subject: str            # item:<attention id> | watch:<action id> | activity:<action id>
    phase: str              # open | cleared | done ; activity: update | end
    digest: str
    message: dict
    title: str = ""
    activity_token: str | None = None

    @property
    def token(self) -> str:
        """Which push token this goes to, as the ledger remembers it (a digest, never the token)."""
        return _digest(self.activity_token if self.channel == "activity" and self.activity_token
                       else self.device.get("push_token"))


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def _due(row: dict | None, phase: str, digest: str | None, now: int, token: str) -> bool:
    """Whether a message still has to go to a device, given what the ledger holds for it. ``token`` is
    the digest of the push token it would go to now: a token called dead, or given up on, is not the
    one a device holds after it registered again."""
    if row is None or row["phase"] != phase or (digest is not None and row["digest"] != digest):
        return True
    if row["state"] == "delivered":
        return False
    if row.get("token") != token:
        return True
    if row["state"] == "dead":
        return False
    return row["attempts"] < MAX_ATTEMPTS and now - row["at"] >= RETRY_BASE * 2 ** (row["attempts"] - 1)


def plan(attention: dict, work: dict, ledger: dict, now: int) -> list[Send]:
    """What to send now. Pure: ``attention`` is ``/api/attention``, ``work`` is ``/api/notifier/devices``
    and ``ledger`` maps ``(subject, device_id)`` to the ledger's row for it."""
    sends: list[Send] = []
    devices = {device["device_id"]: device for device in work.get("devices") or ()}
    items = {item["id"]: item for item in attention.get("items") or ()}
    for item in items.values():
        if not item.get("notify") or not item.get("push"):
            continue
        push = item["push"]
        message = {"type": "alert", "id": item["id"], "kind": item.get("kind"), "title": push["title"],
                   "body": push["body"], "category": push.get("category") or "notice",
                   "interruption": item.get("interruption") or "normal",
                   "target": push.get("target"), "why": push.get("why")}
        for device in devices.values():
            subject = "item:" + item["id"]
            send = Send(device, "alert", subject, "open", _digest(message), message, push["title"])
            row = ledger.get((subject, device["device_id"]))
            # Said again when it turns time-sensitive under a new title (a request only a person can decide
            # now); a body that changes, or an item that calms down, is not.
            escalated = (message["interruption"] == "time_sensitive" and row is not None and row["phase"] == "open"
                         and row["state"] == "delivered" and row.get("title") != push["title"])
            if escalated or _due(row, "open", None, now, send.token):
                sends.append(send)
    # An item that is gone: one silent update replaces its notification, tried again like any other
    # message when it fails. A source the collector could not read has not cleared anything.
    unread = set(attention.get("unavailable") or ())
    for (subject, device_id), row in ledger.items():
        shown = row["phase"] == "open" and row["state"] == "delivered"
        if not subject.startswith("item:") or not (shown or row["phase"] == "cleared" and row["state"] == "failed"):
            continue
        ident, device = subject[5:], devices.get(device_id)
        source = SOURCE.get(row.get("kind"), "operations")
        if ident in items or device is None or source in unread:
            continue
        message = {"type": "alert", "id": ident, "kind": row.get("kind"), "title": "Cleared: " + (row.get("title") or ""),
                   "body": "It no longer needs you.", "category": "notice", "interruption": "passive",
                   "target": None, "why": None}
        send = Send(device, "alert", subject, "cleared", _digest(message), message, row.get("title") or "")
        if shown or _due(row, "cleared", None, now, send.token):
            sends.append(send)
    for watch in work.get("watches") or ():
        device, action = devices.get(watch["device_id"]), watch.get("action") or {}
        if device is None or not action:
            continue
        action_id, state = watch["action_id"], action.get("activity") or {}
        final = action.get("phase") in ("confirmed", "ended")
        if watch.get("activity_token") and device["platform"] == "ios" or device["platform"] == "android":
            event = "end" if final else "update"
            message = {"type": "activity", "event": event, "action_id": action_id, "state": state}
            send = Send(device, "activity", "activity:" + action_id, event, _digest(state), message,
                        action.get("title") or "", watch.get("activity_token"))
            if _due(ledger.get((send.subject, device["device_id"])), event, _digest(state), now, send.token):
                sends.append(send)
        if final:
            message = {"type": "alert", "id": "watch-" + action_id, "kind": "action", "title": action.get("title") or "",
                       "body": action.get("body") or "", "category": "action", "interruption": "normal",
                       "target": {"route": "action", "id": action_id}, "why": None}
            send = Send(device, "alert", "watch:" + action_id, "done", _digest(message), message, action.get("title") or "")
            if _due(ledger.get((send.subject, device["device_id"])), "done", None, now, send.token):
                sends.append(send)
    return sends


def finished_watches(work: dict, ledger: dict) -> list[dict]:
    """Watches with nothing left to send: the action is final and its notification was delivered, or will
    not be (the token is dead, or every attempt failed)."""
    done = []
    for watch in work.get("watches") or ():
        if (watch.get("action") or {}).get("phase") not in ("confirmed", "ended"):
            continue
        row = ledger.get(("watch:" + watch["action_id"], watch["device_id"]))
        if row and row["phase"] == "done" and (row["state"] != "failed" or row["attempts"] >= MAX_ATTEMPTS):
            done.append({"device_id": watch["device_id"], "action_id": watch["action_id"]})
    return done


def report_body(status: dict, pending: list[dict], done: list[dict], limit: int = REPORT_BYTES) -> dict:
    """One report no larger than ``limit`` bytes of JSON: the status, then as many of the unreported
    deliveries, in order, and of the finished watches as fit. Pure. What does not fit goes in the next."""
    body = {"schema": 1, "status": status, "deliveries": [], "watches_done": []}
    size = len(json.dumps(body))
    rows = [{key: row[key] for key in ("at", "device_id", "channel", "subject", "outcome", "detail")} for row in pending]
    for key, values in (("deliveries", rows), ("watches_done", done)):
        for value in values[:REPORT_ROWS]:
            size += len(json.dumps(value)) + 2
            if size > limit:
                return body
            body[key].append(value)
    return body


# -- how it is said to each service ---------------------------------------------

def apns_request(send: Send, bundle_id: str, now: int) -> dict:
    """The APNs request for a message: host, path, headers and JSON payload. Pure."""
    message, device = send.message, send.device
    host = APNS_HOSTS[device.get("environment") or "production"]
    if message["type"] == "activity":
        final = message["event"] == "end"
        aps = {"timestamp": now, "event": message["event"], "content-state": message["state"]}
        if final:
            aps["dismissal-date"] = now + ACTIVITY_LINGER
        elif message["state"].get("job_started") and message["state"].get("job_p50"):
            # Past the job's usual time the lock screen stops saying when it ends (the app sets the same).
            usual_end = message["state"]["job_started"] + message["state"]["job_p50"]
            if usual_end > now:
                aps["stale-date"] = usual_end
        return {"host": host, "path": "/3/device/" + send.activity_token,
                "headers": {"apns-push-type": "liveactivity", "apns-topic": bundle_id + ".push-type.liveactivity",
                            "apns-priority": "10", "apns-expiration": str(now + ALERT_TTL)},
                "payload": {"aps": aps}}
    level = {"time_sensitive": "time-sensitive", "passive": "passive"}.get(message["interruption"], "active")
    aps = {"alert": {"title": message["title"], "body": message["body"]}, "interruption-level": level,
           "category": CATEGORY_PREFIX + message["category"], "thread-id": message.get("kind") or "notice"}
    if level != "passive":
        aps["sound"] = "default"
    return {"host": host, "path": "/3/device/" + device["push_token"],
            "headers": {"apns-push-type": "alert", "apns-topic": bundle_id,
                        "apns-priority": "5" if level == "passive" else "10",
                        "apns-collapse-id": message["id"], "apns-expiration": str(now + ALERT_TTL)},
            "payload": {"aps": aps, "cifleet": {"id": message["id"], "kind": message.get("kind"),
                                                "target": message.get("target"), "why": message.get("why")}}}


def fcm_request(send: Send) -> dict:
    """The FCM HTTP v1 message. Data only, so the app draws the notification itself (its buttons, its
    ongoing notification for an action in flight) whether or not it is in front. Every value is a
    string, as FCM requires. Pure."""
    message = send.message
    if message["type"] == "activity":
        data = {"type": "activity", "event": message["event"], "action_id": message["action_id"]}
        data |= {key: "" if value is None else str(value) for key, value in message["state"].items()}
        collapse = "activity-" + message["action_id"]
    else:
        target, why = message.get("target") or {}, message.get("why") or {}
        data = {"type": "alert", "id": message["id"], "kind": message.get("kind") or "", "title": message["title"],
                "body": message["body"], "category": message["category"], "interruption": message["interruption"],
                "route": target.get("route") or "", "route_id": target.get("id") or "",
                "why_route": why.get("route") or "", "why_id": why.get("id") or ""}
        collapse = message["id"]
    return {"message": {"token": send.device["push_token"], "data": data,
                        "android": {"priority": "HIGH", "collapse_key": collapse, "ttl": f"{ALERT_TTL}s"}}}


# -- subprocesses ---------------------------------------------------------------

def run(argv, stdin: bytes = b"", pass_fds=()) -> tuple[int, bytes, str]:
    """Run a helper. Its input goes on standard input; nothing secret is in ``argv``. One that does not
    end in time is stopped and answers as a failure (124, as ``timeout`` does), like any other exit."""
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, pass_fds=pass_fds, timeout=HELPER_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        return 124, b"", f"{argv[0]} did not finish within {HELPER_SECONDS} s"
    return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace").strip()


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def curl_config(url: str, headers: dict, body: bytes | str, *, http2: bool) -> bytes:
    """A request as a curl config file, for ``curl --config -``."""
    body = body.decode() if isinstance(body, bytes) else body
    lines = ["url = " + _quoted(url), 'request = "POST"', "silent", "show-error", "max-time = 20",
             'write-out = "\\n%{http_code} %{http_version}"']
    if http2:
        lines.append("http2")
    lines += ["header = " + _quoted(f"{name}: {value}") for name, value in headers.items()]
    lines.append("data-binary = " + _quoted(body))
    return ("\n".join(lines) + "\n").encode()


def post(runner, url: str, headers: dict, body, *, http2: bool = False) -> tuple[int, str, dict]:
    """POST through curl. Answers the status, the HTTP version spoken and the JSON body; status 0 when
    there was no answer, with the reason under ``error``."""
    code, out, err = runner(["curl", "--config", "-"], curl_config(url, headers, body, http2=http2))
    text, _, tail = out.decode("utf-8", "replace").rpartition("\n")
    parts = tail.split()
    if code != 0 or len(parts) != 2 or not parts[0].isdigit() or parts[0] == "000":
        return 0, "", {"error": err or f"curl exited {code}"}
    try:
        answer = json.loads(text) if text.strip() else {}
    except ValueError:
        answer = {"error": text.strip()[:200]}
    return int(parts[0]), parts[1], answer if isinstance(answer, dict) else {}


def capabilities(runner=run, which=shutil.which) -> dict:
    """What this host's tools can do: ``{"curl": reason or "", "http2": ..., "openssl": ...}``; an empty
    string means present. APNs speaks only HTTP/2, so a curl without it cannot deliver to iOS."""
    found = {"curl": "", "http2": "", "openssl": ""}
    if not which("curl"):
        found["curl"] = found["http2"] = "curl is not installed on the notifier's host"
    else:
        code, out, _ = runner(["curl", "--version"])
        features = next((line for line in out.decode("utf-8", "replace").splitlines() if line.startswith("Features:")), "")
        if code != 0:
            found["curl"] = found["http2"] = "curl does not run on the notifier's host"
        elif "HTTP2" not in features.split():
            found["http2"] = "curl on the notifier's host has no HTTP/2 support, which APNs requires"
    if not which("openssl"):
        found["openssl"] = "openssl is not installed on the notifier's host"
    return found


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def raw_signature(der: bytes) -> bytes:
    """An ECDSA signature as JWS wants it (r and s, 32 bytes each) from the DER openssl writes."""
    if len(der) < 8 or der[0] != 0x30:
        raise ValueError("not a DER signature")
    at = 2 + (der[1] & 0x7F if der[1] & 0x80 else 0)
    parts = []
    for _ in range(2):
        if der[at] != 0x02:
            raise ValueError("not a DER signature")
        size = der[at + 1]
        number = der[at + 2:at + 2 + size].lstrip(b"\x00")
        if len(number) > 32:
            raise ValueError("signature is not P-256")
        parts.append(number.rjust(32, b"\x00"))
        at += 2 + size
    return b"".join(parts)


def sign(runner, signing_input: bytes, *, key_file: str | None = None, key_pem: str | None = None) -> bytes:
    """SHA-256 signature by openssl with a key in a file, or with a PEM that is handed over a pipe."""
    if key_pem is None:
        code, out, err = runner(["openssl", "dgst", "-sha256", "-sign", key_file], signing_input)
    else:
        reader, writer = os.pipe()
        try:
            os.write(writer, key_pem.encode())
            os.close(writer)
            code, out, err = runner(["openssl", "dgst", "-sha256", "-sign", f"/dev/fd/{reader}"], signing_input,
                                    pass_fds=(reader,))
        finally:
            os.close(reader)
    if code != 0 or not out:
        raise PushUnavailable("openssl could not sign with the configured key" + (f": {err[:120]}" if err else ""))
    return out


def jwt(header: dict, claims: dict, signer) -> str:
    signing_input = (_b64(json.dumps(header, separators=(",", ":")).encode()) + "."
                     + _b64(json.dumps(claims, separators=(",", ":")).encode()))
    return signing_input + "." + _b64(signer(signing_input.encode()))


class PushUnavailable(Exception):
    """A service refused the notifier itself, not one message; the text is the notifier's status for it
    until a delivery is accepted again."""


class Service:
    """What APNs and FCM share: whether the service can be used, and what the notifier says of it.

    ``reason`` is what the configuration or the host lacks: found once, at start, and standing.
    ``trouble`` is what the service answered while running (``PushUnavailable``): deliveries to it wait
    until ``retry_at``, a pause that doubles with each refusal in a row, and are then tried again. An
    answer that shows the service took the notifier's credential (``answered``) clears it."""

    def __init__(self, config: dict | None, tools: dict, runner=run):
        self.runner, self.config = runner, config or {}
        self.trouble, self.refusals, self.retry_at = "", 0, 0
        self.reason = self._check(tools)

    def status(self) -> dict:
        said = self.reason or self.trouble
        return {"state": "unavailable" if said else "ok", "detail": clip(said, DETAIL_CHARS)}

    def usable(self, now: int) -> bool:
        return not self.reason and now >= self.retry_at

    def refused(self, why: str, now: int) -> None:
        self.trouble, self.refusals = why, self.refusals + 1
        self.retry_at = now + min(UNAVAILABLE_MAX, UNAVAILABLE_BASE * 2 ** (self.refusals - 1))

    def answered(self) -> None:
        self.trouble, self.refusals, self.retry_at = "", 0, 0


@dataclass
class Outcome:
    state: str              # delivered | failed | dead
    detail: str = ""


class Apns(Service):
    """Apple Push Notification service: token authentication (.p8, ES256) over HTTP/2."""

    def __init__(self, config: dict | None, tools: dict, runner=run):
        self.jwt, self.jwt_at = "", 0
        super().__init__(config, tools, runner)

    def _check(self, tools) -> str:
        missing = [key for key in ("key_file", "key_id", "team_id", "bundle_id") if not self.config.get(key)]
        if missing:
            return "no APNs key is configured for the notifier (" + ", ".join("apns." + key for key in missing) + ")"
        if tools["http2"] or tools["openssl"]:
            return tools["http2"] or tools["openssl"]
        path = Path(os.path.expandvars(self.config["key_file"]))
        if not path.is_file() or not os.access(path, os.R_OK):
            return "the APNs key file cannot be read by the notifier"
        self.key_file = str(path)
        return ""

    def _token(self, now: int) -> str:
        if not self.jwt or now - self.jwt_at > 3000:  # APNs wants one between 20 and 60 minutes old at most
            signer = lambda data: raw_signature(sign(self.runner, data, key_file=self.key_file))
            self.jwt = jwt({"alg": "ES256", "kid": self.config["key_id"]}, {"iss": self.config["team_id"], "iat": now}, signer)
            self.jwt_at = now
        return self.jwt

    def deliver(self, send: Send, now: int) -> Outcome:
        request = apns_request(send, self.config["bundle_id"], now)
        for attempt in (1, 2):
            headers = {"authorization": "bearer " + self._token(now), **request["headers"]}
            status, version, body = post(self.runner, f"https://{request['host']}{request['path']}", headers,
                                         json.dumps(request["payload"]), http2=True)
            reason = body.get("reason") or body.get("error") or ""
            if status == 403 and reason == "ExpiredProviderToken" and attempt == 1:
                self.jwt = ""
                continue
            break
        if status == 200:
            return Outcome("delivered", "accepted by APNs")
        if status == 0:
            return Outcome("failed", "APNs was not reached: " + reason[:160])
        if version != "2":
            raise PushUnavailable(f"APNs was reached over HTTP/{version}, not HTTP/2; nothing was delivered")
        if status == 410 or reason in APNS_DEAD:
            return Outcome("dead", f"APNs: {reason or status}")
        if status == 403:
            raise PushUnavailable(f"APNs rejected the notifier's key ({reason or 403}); check the key ID, team ID and topic")
        return Outcome("failed", f"APNs answered {status}" + (f" {reason}" if reason else ""))


class Fcm(Service):
    """Firebase Cloud Messaging HTTP v1 with a service account (RS256 assertion, OAuth access token)."""

    def __init__(self, config: dict | None, tools: dict, runner=run):
        self.access, self.expires = "", 0
        self.account: dict = {}
        super().__init__(config, tools, runner)

    def _check(self, tools) -> str:
        if not self.config.get("service_account_file"):
            return "no Firebase service account is configured for the notifier (fcm.service_account_file)"
        if tools["curl"] or tools["openssl"]:
            return tools["curl"] or tools["openssl"]
        try:
            account = json.loads(Path(os.path.expandvars(self.config["service_account_file"])).read_text())
        except (OSError, ValueError):
            return "the Firebase service account file cannot be read by the notifier"
        if not all(isinstance(account.get(key), str) and account[key] for key in ("client_email", "private_key", "project_id")):
            return "the Firebase service account file lacks client_email, private_key or project_id"
        self.account = account
        return ""

    def _token(self, now: int) -> str:
        if self.access and now < self.expires - 60:
            return self.access
        signer = lambda data: sign(self.runner, data, key_pem=self.account["private_key"])
        assertion = jwt({"alg": "RS256", "typ": "JWT"},
                        {"iss": self.account["client_email"], "scope": FCM_SCOPE, "aud": FCM_TOKEN_URL,
                         "iat": now, "exp": now + 3600}, signer)
        form = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
        status, _, body = post(self.runner, FCM_TOKEN_URL, {"content-type": "application/x-www-form-urlencoded"}, form)
        if status == 0:
            raise ConnectionError("Google's token service was not reached: " + str(body.get("error"))[:160])
        if status != 200 or not isinstance(body.get("access_token"), str):
            raise PushUnavailable("Google rejected the Firebase service account ("
                                  f"{body.get('error_description') or body.get('error') or status})")
        self.access, self.expires = body["access_token"], now + int(body.get("expires_in") or 3600)
        return self.access

    def deliver(self, send: Send, now: int) -> Outcome:
        url = f"https://fcm.googleapis.com/v1/projects/{self.account['project_id']}/messages:send"
        for attempt in (1, 2):
            try:
                token = self._token(now)
            except ConnectionError as error:
                return Outcome("failed", str(error))
            status, _, body = post(self.runner, url, {"authorization": "Bearer " + token,
                                                      "content-type": "application/json"}, json.dumps(fcm_request(send)))
            if status == 401 and attempt == 1:
                self.access = ""
                continue
            break
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = next((detail.get("errorCode") for detail in error.get("details") or ()
                     if isinstance(detail, dict) and detail.get("errorCode")), "") or error.get("status") or ""
        if status == 200:
            return Outcome("delivered", "accepted by FCM")
        if status == 0:
            return Outcome("failed", "FCM was not reached: " + str(body.get("error"))[:160])
        # Only these say the token is gone. INVALID_ARGUMENT is FCM's answer to any malformed request (a
        # payload it will not take, a field too long) and says nothing about the device.
        if status == 404 or code == "UNREGISTERED":
            return Outcome("dead", f"FCM: {code or status}")
        if status in (401, 403):
            raise PushUnavailable(f"FCM rejected the notifier's service account ({code or status})")
        return Outcome("failed", f"FCM answered {status}" + (f" {code}" if code else ""))


# -- the ledger -----------------------------------------------------------------

LEDGER_DDL = (
    """CREATE TABLE IF NOT EXISTS sent (
      subject TEXT NOT NULL, device_id TEXT NOT NULL, phase TEXT NOT NULL, digest TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('delivered','failed','dead')), attempts INTEGER NOT NULL,
      at INTEGER NOT NULL, kind TEXT, title TEXT, token TEXT, PRIMARY KEY(subject, device_id))""",
    """CREATE TABLE IF NOT EXISTS log (
      seq INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, device_id TEXT NOT NULL, channel TEXT NOT NULL,
      subject TEXT NOT NULL, phase TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL,
      reported INTEGER NOT NULL DEFAULT 0)""",
)


class Ledger:
    """What was sent to whom, and every delivery outcome until the collector has been told of it."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None)
        for sql in LEDGER_DDL:
            self.db.execute(sql)
        if "token" not in [column[1] for column in self.db.execute("PRAGMA table_info(sent)")]:
            self.db.execute("ALTER TABLE sent ADD COLUMN token TEXT")  # a ledger from before outcomes named their token

    def close(self):
        self.db.close()

    def rows(self) -> dict:
        cursor = self.db.execute("SELECT subject, device_id, phase, digest, state, attempts, at, kind, title, token FROM sent")
        names = [column[0] for column in cursor.description]
        return {(row[0], row[1]): dict(zip(names, row)) for row in cursor.fetchall()}

    def record(self, send: Send, outcome: Outcome, now: int) -> None:
        """One outcome: the ``sent`` row and the ``log`` line together, or neither."""
        key = (send.subject, send.device["device_id"])
        self.db.execute("BEGIN IMMEDIATE")
        try:
            previous = self.db.execute("SELECT phase, digest, attempts, token FROM sent WHERE subject=? AND device_id=?",
                                       key).fetchone()
            again = previous and previous[0] == send.phase and previous[1] == send.digest and previous[3] == send.token
            self.db.execute(
                """INSERT INTO sent (subject, device_id, phase, digest, state, attempts, at, kind, title, token)
                   VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(subject, device_id) DO UPDATE SET
                   phase=excluded.phase, digest=excluded.digest, state=excluded.state, attempts=excluded.attempts,
                   at=excluded.at, kind=excluded.kind, title=excluded.title, token=excluded.token""",
                (*key, send.phase, send.digest, outcome.state, (previous[2] + 1) if again else 1, now,
                 send.message.get("kind"), send.title, send.token))
            self.db.execute("INSERT INTO log (at, device_id, channel, subject, phase, outcome, detail) VALUES (?,?,?,?,?,?,?)",
                            (now, key[1], send.channel, send.subject, send.phase, outcome.state,
                             clip(outcome.detail, DETAIL_CHARS)))
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def unreported(self) -> list[dict]:
        rows = self.db.execute("SELECT seq, at, device_id, channel, subject, outcome, detail FROM log "
                               "WHERE reported=0 ORDER BY seq LIMIT ?", (REPORT_ROWS,)).fetchall()
        return [{"seq": seq, "at": at, "device_id": device, "channel": channel,
                 "subject": subject.split(":", 1)[1], "outcome": outcome, "detail": detail}
                for seq, at, device, channel, subject, outcome, detail in rows]

    def reported(self, through: int) -> None:
        self.db.execute("UPDATE log SET reported=1 WHERE seq<=?", (through,))

    def maintain(self, now: int, watching=()) -> None:
        """Forget what is old: rows of items long cleared and of actions no longer watched."""
        keep = {"watch:" + action for action in watching} | {"activity:" + action for action in watching}
        cutoff = now - LEDGER_DAYS * 86400
        for subject, in self.db.execute("SELECT DISTINCT subject FROM sent WHERE at<? AND phase!='open'", (cutoff,)).fetchall():
            if subject not in keep:
                self.db.execute("DELETE FROM sent WHERE subject=?", (subject,))
        self.db.execute("DELETE FROM log WHERE reported=1 AND seq<=(SELECT MAX(seq) FROM log)-?", (LOG_ROWS,))


# -- the loop -------------------------------------------------------------------

@dataclass
class Notifier:
    collector: str
    token: str
    ledger: Ledger
    services: dict            # platform -> Apns | Fcm
    clock: object = time.time
    fetch: object = None      # (path, body or None) -> dict; the collector over loopback
    said: list = field(default_factory=list)

    def __post_init__(self):
        self.fetch = self.fetch or self._http

    def _http(self, path: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(self.collector + path, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def status(self) -> dict:
        return {"apns": self.services["ios"].status(), "fcm": self.services["android"].status(), "version": VERSION}

    def cycle(self) -> list[tuple[Send, Outcome]]:
        """One pass: read, send what is due, tell the collector what happened. Raises when the collector
        cannot be read; a delivery that fails is an outcome, not an error."""
        now = int(self.clock())
        attention = self.fetch("/api/attention")
        work = self.fetch("/api/notifier/devices")
        results = []
        for send in plan(attention, work, self.ledger.rows(), now):
            service = self.services[send.device["platform"]]
            if not service.usable(now):
                continue  # said in the status; nothing is attempted, nothing is recorded as failed, and it stays due
            try:
                outcome = service.deliver(send, now)
            except PushUnavailable as error:
                service.refused(str(error), now)
                continue
            if outcome.state != "failed":
                service.answered()  # it took the notifier's credential: accepted, or told us the token is dead
            self.ledger.record(send, outcome, now)
            results.append((send, outcome))
        self.report(work, now)
        self.ledger.maintain(now, [watch["action_id"] for watch in work.get("watches") or ()])
        return results

    def report(self, work: dict, now: int) -> None:
        """Tell the collector: the status, every outcome it has not been told and the finished watches, in
        as many reports as their bytes need. A row the collector could not use is counted in its answer
        and said here; it is not sent again, so one bad row cannot hold the rest back."""
        done = finished_watches(work, self.ledger.rows())
        for _ in range(REPORT_BATCHES):
            pending = self.ledger.unreported()
            body = report_body(self.status(), pending, done)
            answer = self.fetch("/api/notifier/report", body)
            taken = len(body["deliveries"])
            if taken:
                self.ledger.reported(pending[taken - 1]["seq"])
            done = done[len(body["watches_done"]):]
            skipped = answer.get("skipped") if isinstance(answer, dict) else 0
            if skipped:
                print(f"the collector skipped {skipped} of the rows reported to it", file=sys.stderr, flush=True)
            if taken == len(pending) < REPORT_ROWS and not done:
                break

    def run_forever(self, interval: float = INTERVAL) -> None:
        while True:
            started = time.time()
            try:
                for send, outcome in self.cycle():
                    print(f"{outcome.state}: {send.channel} {send.subject} to {send.device['device_id']}: {outcome.detail}",
                          flush=True)
                trouble = ""
            except (urllib.error.URLError, OSError, ValueError, sqlite3.Error) as error:
                trouble = f"cycle failed: {type(error).__name__}: {error}"
            status = "; ".join(f"{name}: {said['detail']}" for name, said in self.status().items()
                               if isinstance(said, dict) and said["state"] != "ok")
            for line in (trouble, status and "not delivering: " + status):
                if line and line not in self.said[-2:]:  # say a standing condition once, not every pass
                    print(line, file=sys.stderr, flush=True)
            self.said = [trouble, status and "not delivering: " + status]
            time.sleep(max(1.0, interval - (time.time() - started)))


def load(config: dict, runner=run) -> Notifier:
    collector = str(config.get("collector") or "http://127.0.0.1:8790").rstrip("/")
    host = urllib.parse.urlsplit(collector).hostname or ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("collector must be the collector's loopback address: its notifier routes are served only there")
    token = config.get("token") or Path(os.path.expandvars(config["token_file"])).read_text().strip()
    if not re.fullmatch(r"[!-~]{32,256}", token):
        raise ValueError("the notifier credential must be 32 to 256 printable characters")
    path = config.get("db", "/var/lib/ci-fleet-notifier/notifier.db")
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    tools = capabilities(runner)
    return Notifier(collector=collector, token=token, ledger=Ledger(path),
                    services={"ios": Apns(config.get("apns"), tools, runner), "android": Fcm(config.get("fcm"), tools, runner)})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ci-fleet notifier: APNs and FCM push for what needs a person")
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    default = os.environ.get("CI_FLEET_NOTIFIER_CONFIG") or (
        f"{credentials}/notifier.json" if credentials else "/etc/ci-fleet/notifier.json")
    parser.add_argument("--config", default=default)
    parser.add_argument("--check", action="store_true",
                        help="say what this host and configuration can deliver to, then exit (0 when both services can be used)")
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text())
    notifier = load(config)
    status = notifier.status()
    for name in ("apns", "fcm"):
        print(f"{name}: {status[name]['state']}" + (f": {status[name]['detail']}" if status[name]["detail"] else ""), flush=True)
    if args.check:
        return 0 if all(status[name]["state"] == "ok" for name in ("apns", "fcm")) else 1
    notifier.run_forever(float(config.get("interval", INTERVAL)))
    return 0
