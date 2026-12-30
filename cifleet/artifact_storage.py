"""Fixed-scope Forgejo artifact inventory and collector-side operator controls."""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .overflow_aws import sigv4_headers

BUCKET = os.environ.get("CI_FLEET_ARTIFACT_BUCKET", "")
REGION = os.environ.get("CI_FLEET_ARTIFACT_REGION", "us-east-1")
PREFIX = "actions_artifacts/"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
ALLOCATION_TAG = "plurx-overflow=1"
MONTHLY_BUDGET_USD = 180
CHECK_FRESH_S = 3600
OWNER_FRESH_S = 120
PROBE_TIMEOUT_S = 58
PROBE_RESPONSE_LIMIT = 512
BILLING_FRESH_S = 2 * 86400
DOCUMENT_LIMIT = 16384
META_KEY = "artifact_storage_verification_v1"
BACKEND_KEY = "artifact_storage_backend_v1"
OP_ID = re.compile(r"[a-f0-9]{32}\Z")
MIGRATION_STATES = ("running", "pausing", "paused", "interrupted", "complete", "failed")
TRANSITIONS = {"pause": ("running",), "resume": ("paused", "interrupted")}


class StorageError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class S3Inventory:
    """List only the designated prefix. Never expose keys or follow signed redirects."""

    def __init__(self, credentials, *, opener=None):
        self.credentials = credentials
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def __call__(self):
        access, secret, session = self.credentials()
        if any(not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,4096}", value)
               for value in (access, secret, session or access)):
            raise ValueError("invalid S3 credential")
        if not BUCKET or not re.fullmatch(r"[a-z0-9-]+", REGION):
            raise ValueError("Configure CI_FLEET_ARTIFACT_BUCKET and CI_FLEET_ARTIFACT_REGION")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", BUCKET):
            raise ValueError("Invalid artifact bucket")
        host = f"{BUCKET}.s3.{REGION}.amazonaws.com"
        count = size = 0
        continuation = None
        deadline = time.monotonic() + 45
        seen = set()
        for _ in range(250):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            params = {"encoding-type": "url", "list-type": "2", "prefix": PREFIX}
            if continuation:
                params["continuation-token"] = continuation
            query = urllib.parse.urlencode(sorted(params.items()), quote_via=urllib.parse.quote)
            extra = {"x-amz-content-sha256": EMPTY_SHA256}
            if session:
                extra["x-amz-security-token"] = session
            headers = sigv4_headers(method="GET", host=host, path="/", query=query, payload=b"",
                                    region=REGION, service="s3", access_key=access, secret_key=secret,
                                    now=dt.datetime.now(dt.timezone.utc), extra=extra)
            request = urllib.request.Request(f"https://{host}/?{query}", headers=headers)
            with self.opener.open(request, timeout=min(5, remaining)) as response:
                reported_region = response.headers.get("x-amz-bucket-region")
                if reported_region and reported_region != REGION:
                    raise ValueError("unexpected S3 region")
                raw = response.read(2 * 1024 * 1024 + 1)
            if time.monotonic() > deadline:
                raise TimeoutError()
            if len(raw) > 2 * 1024 * 1024 or b"<!" in raw:
                raise ValueError("invalid S3 inventory response")
            page = ET.fromstring(raw)
            ns = "{http://s3.amazonaws.com/doc/2006-03-01/}"
            if page.tag != ns + "ListBucketResult" or page.findtext(ns + "Name") != BUCKET:
                raise ValueError("unexpected S3 inventory result")
            if urllib.parse.unquote(page.findtext(ns + "Prefix", "")) != PREFIX:
                raise ValueError("unexpected S3 prefix")
            for row in page.findall(ns + "Contents"):
                object_size = int(row.findtext(ns + "Size", "-1"))
                key = urllib.parse.unquote(row.findtext(ns + "Key", ""))
                if object_size < 0 or not key.startswith(PREFIX):
                    raise ValueError("invalid S3 inventory row")
                count += 1
                size += object_size
            truncated = page.findtext(ns + "IsTruncated")
            if truncated == "false":
                return {"objects": count, "bytes": size}
            continuation = page.findtext(ns + "NextContinuationToken")
            if truncated != "true" or not continuation or len(continuation) > 4096 or continuation in seen:
                raise ValueError("invalid S3 pagination")
            seen.add(continuation)
        raise ValueError("S3 inventory exceeded the page limit")



def inventory_error(error):
    """The provider and collector report only bounded, receipt-safe failures."""
    if isinstance(error, urllib.error.HTTPError):
        error.close()
        return {"error": "aws_http", "status": error.code}
    if isinstance(error, (TimeoutError, urllib.error.URLError)):
        return {"error": "aws_unreachable"}
    return {"error": "provider_error"}


class InventoryError(RuntimeError):
    pass


class InventoryProbe:
    """Connect to a local listing-only provider. The request carries no input."""

    def __init__(self, path):
        self.path = path

    def __call__(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(PROBE_TIMEOUT_S)
                connection.connect(self.path)
                with connection.makefile("rb") as stream:
                    raw = stream.readline(PROBE_RESPONSE_LIMIT + 1)
            if not raw.endswith(b"\n") or len(raw) > PROBE_RESPONSE_LIMIT:
                raise ValueError("invalid inventory frame")
            value = json.loads(raw)
            if type(value) is not dict or value.get("schema_version") != 1:
                raise ValueError("invalid inventory response")
        except TimeoutError as error:
            raise InventoryError("The inventory provider exceeded its time limit.") from error
        except (OSError, ValueError, RecursionError) as error:
            raise InventoryError("The local S3 inventory provider is unavailable.") from error

        status = value.get("status")
        if value.get("error") == "aws_http" and type(status) is int and 100 <= status <= 599:
            raise InventoryError(f"AWS S3 returned HTTP {status}.")
        if value.get("error") == "aws_unreachable":
            raise InventoryError("AWS S3 could not be reached before the request deadline.")
        if (set(value) == {"schema_version", "objects", "bytes"} and _count(value["objects"]) is not None
                and _count(value["bytes"]) is not None):
            return {key: value[key] for key in ("objects", "bytes")}
        raise InventoryError("S3 inventory failed. Check the provider credential and response.")


def _read_document(path):
    if path:
        try:
            with Path(path).open("rb") as source:
                raw = source.read(DOCUMENT_LIMIT + 1)
            if len(raw) <= DOCUMENT_LIMIT:
                value = json.loads(raw)
                if isinstance(value, dict) and value.get("schema_version") == 1:
                    return value
        except (OSError, ValueError, RecursionError):
            pass
    return {}


def _number(value):
    return (type(value) in (float, int) and 0 <= value <= 10**18 and math.isfinite(value))


def _count(value):
    return value if type(value) is int and 0 <= value <= 10**18 else None


def _freshness(at, now, limit):
    if not _number(at) or not at:
        return {"observed_at": None, "freshness": "unknown"}
    return {"observed_at": at, "freshness": "fresh" if -10 <= now - at <= limit else "stale"}


def _migration(value, now, *, controllable=False):
    if not isinstance(value, dict) or value.get("state") not in MIGRATION_STATES:
        return None
    identity = value.get("operation_id")
    identity = identity if isinstance(identity, str) and OP_ID.fullmatch(identity) else None
    revision = _count(value.get("revision"))
    evidence = _freshness(value.get("observed_at"), now, OWNER_FRESH_S)
    actions = [action for action, states in TRANSITIONS.items() if value["state"] in states]
    if not (controllable and identity and revision is not None and evidence["freshness"] == "fresh"):
        actions = []
    elif value.get("worker_attached") is not True and "resume" in actions:
        actions.remove("resume")
    return {
        "state": value["state"], "operation_id": identity, "revision": revision, **evidence,
        "ownership": "managed" if controllable else "external", "actions": actions,
        "worker_attached": controllable and value.get("worker_attached") is True,
        "receipt_issue": _receipt_issue(value.get("receipt_issue")),
        **{key: _count(value.get(key)) for key in ("copied", "already_verified", "issues", "verified_bytes",
                                                  "total_objects", "total_bytes", "through_id")},
    }


def _receipt_issue(value):
    issues = ("receipt_incomplete", "totals_unavailable", "totals_mismatch", "totals_conflict", "duplicate_destination")
    return value if value in issues else None


def _billing(raw, now):
    period = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m")
    if (not isinstance(raw, dict) or raw.get("period") != period or raw.get("source") != "aws_budgets"
            or raw.get("allocation_tag") != ALLOCATION_TAG or raw.get("currency") != "USD"
            or raw.get("limit") != MONTHLY_BUDGET_USD):
        return {"freshness": "unknown", "period": period}
    evidence = _freshness(raw.get("observed_at"), now, BILLING_FRESH_S)
    if evidence["observed_at"] is None:
        return {"freshness": "unknown", "period": period}
    return {**evidence, "period": period, **{
        field: raw[field] if type(raw.get(field)) in (int, float) and _number(abs(raw[field])) else None
        for field in ("actual", "forecast")
    }}


class OwnerConnection(http.client.HTTPConnection):
    """A local, permission-controlled owner interface. No AWS or operator credentials cross it."""

    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class CopyOwner:
    def __init__(self, path):
        self.path = path

    def request(self, command=None):
        connection = OwnerConnection(self.path)
        try:
            connection.request("POST" if command else "GET", "/migration",
                               body=json.dumps(command) if command else None,
                               headers={"Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status == 409:
                    raise StorageError(409, "The copy changed before the request reached its owner. Refresh and review it.")
                if response.status != 200:
                    raise OSError("copy owner unavailable")
                raw = response.read(DOCUMENT_LIMIT + 1)
                value = json.loads(raw) if len(raw) <= DOCUMENT_LIMIT else None
                if not isinstance(value, dict) or value.get("schema_version") != 1:
                    raise ValueError("invalid copy owner response")
                return value
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
            raise StorageError(503, "Copy owner unavailable. Refresh the migration state before retrying.") from error
        finally:
            connection.close()


class ArtifactStorage:
    def __init__(self, config, store, clock, *, inventory=None, owner=None):
        self.config, self.store, self.clock = config, store, clock
        probe = config.get("inventory_socket")
        self.inventory = inventory or (InventoryProbe(probe) if probe else None)
        self.owner = owner or (CopyOwner(config["owner_socket"]) if config.get("owner_socket") else None)
        self.lock = threading.Lock()
        self.worker = None

    def accept_backend(self, host, raw, now):
        """Keep the forge host agent's observation of the active backend.

        The agent token is shared by the fleet, so the host name is what a report claims, not proof of
        origin. The fact is shown to operators and gates nothing.
        """
        if not self.config.get("forge_host") or host != self.config["forge_host"] or not isinstance(raw, dict):
            return
        backend, at = raw.get("active_backend"), raw.get("observed_at")
        if backend not in ("local", "s3") or not _number(at) or not 0 < at <= now + 10:
            return
        with self.lock:
            last = self.store.meta(BACKEND_KEY, {}, max_bytes=DOCUMENT_LIMIT)
            if at > (last.get("observed_at") or 0):
                self.store.set_meta(BACKEND_KEY, {"active_backend": backend, "observed_at": at})

    def _check(self):
        check = self.store.meta(META_KEY, {}, max_bytes=DOCUMENT_LIMIT)
        if check.get("state") == "running" and self.worker is None:
            return dict(check, state="interrupted", error="Verification ended before the collector recorded a result.")
        return check

    def view(self, estimate=None):
        now = self.clock()
        evidence = _read_document(self.config.get("evidence_path"))
        # With the forge on another host nothing here can observe its backend, so a file's claim is not used.
        fact = (self.store.meta(BACKEND_KEY, {}, max_bytes=DOCUMENT_LIMIT)
                if self.config.get("forge_host") else evidence)
        backend = fact.get("active_backend")
        backend_at = _freshness(fact.get("observed_at"), now, CHECK_FRESH_S)
        with self.lock:
            check = self._check()
        success = check.get("success") or {}
        check_age = _freshness(success.get("at"), now, CHECK_FRESH_S)
        migration = None
        owner_error = None
        if self.owner:
            try:
                migration = _migration(self.owner.request(), now, controllable=True)
                if migration is None:
                    owner_error = "Copy owner has no active operation."
            except StorageError as error:
                owner_error = str(error)
        if migration is None:
            migration = _migration(evidence.get("migration"), now)
        return {
            "schema_version": 1, "bucket": BUCKET, "region": REGION, "prefix": PREFIX,
            "active_backend": backend if backend in ("local", "s3") else "unknown", "backend_evidence": backend_at,
            "verification": {
                "available": self.inventory is not None, "state": check.get("state", "never checked"),
                "last_attempt_at": check.get("started_at"), "error": check.get("error"),
                "objects": success.get("objects"), "bytes": success.get("bytes"), **check_age,
            },
            "migration": migration, "owner_error": owner_error,
            "cost": {
                "allocation_tag": ALLOCATION_TAG, "monthly_budget_usd": MONTHLY_BUDGET_USD,
                "billing": _billing(evidence.get("billing"), now), "estimate": estimate,
            },
        }

    def _verify(self, actor, reason):
        if self.inventory is None:
            raise StorageError(503, "The read-only S3 inventory provider is unavailable.")
        with self.lock:
            if self.worker is not None:
                raise StorageError(409, "A bucket verification is already running.")
            previous = self._check()
            now = self.clock()
            if 0 <= now - previous.get("started_at", -60) < 30 and previous.get("state") in ("ok", "error"):
                raise StorageError(409, "Wait 30 seconds between verification requests.")
            current = {"state": "running", "started_at": now, "success": previous.get("success")}
            self.store.audit(actor, "artifact.verify", BUCKET, reason, "requested")
            self.store.set_meta(META_KEY, current)
            worker = threading.Thread(target=self._run_check, args=(current,), name="artifact-s3-inventory", daemon=True)
            self.worker = worker
            try:
                worker.start()
            except RuntimeError:
                self.worker = None
                raise StorageError(503, "Verification could not start.") from None
        return {"state": "running"}

    def _run_check(self, check):
        try:
            inventory = self.inventory()
            check = dict(check, state="ok", success={"at": self.clock(), **inventory})
        except InventoryError as error:
            check = dict(check, state="error", error=str(error))
        except Exception:
            check = dict(check, state="error", error="S3 inventory failed. Check the provider credential and response.")
        finally:
            with self.lock:
                try:
                    self.store.set_meta(META_KEY, check)
                finally:
                    self.worker = None

    def operate(self, action, actor, body):
        if not isinstance(body, dict) or set(body) != ({"reason"} if action == "verify" else
                                                       {"reason", "operation_id", "revision"}):
            raise StorageError(400, "Send the reason and, for a copy, its exact operation ID and revision.")
        reason = body["reason"]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512 or not reason.isprintable():
            raise StorageError(400, "Enter a reason of 1 to 512 printable characters.")
        reason = reason.strip()
        if action == "verify":
            return self._verify(actor, reason)
        identity, revision = body["operation_id"], body["revision"]
        if not isinstance(identity, str) or not OP_ID.fullmatch(identity) or _count(revision) is None:
            raise StorageError(400, "Invalid operation ID or revision.")
        if self.owner is None:
            raise StorageError(409, "This copy has no managed owner.")
        state = _migration(self.owner.request(), self.clock(), controllable=True)
        if (state is None or state["operation_id"] != identity or state["revision"] != revision
                or action not in state["actions"]):
            self.store.audit(actor, f"artifact.{action}", identity, reason, "refused: copy changed or unavailable")
            raise StorageError(409, "Refresh and review the copy. Its operation, revision or state changed.")
        self.store.audit(actor, f"artifact.{action}", identity, reason, f"requested at revision {revision}")
        try:
            reply = self.owner.request(dict(body, action=action, actor=actor, reason=reason))
            state = _migration(reply, self.clock(), controllable=True)
            accepted_states = ("pausing", "paused") if action == "pause" else ("running",)
            if (state is None or state["operation_id"] != identity or state["revision"] != revision + 1
                    or state["state"] not in accepted_states):
                raise StorageError(503, "Copy owner response could not be confirmed. Refresh before retrying.")
        except StorageError as error:
            result = "refused by owner" if error.status == 409 else "outcome unknown"
            self.store.audit(actor, f"artifact.{action}", identity, reason, result)
            raise
        self.store.audit(actor, f"artifact.{action}", identity, reason, f"accepted at revision {state['revision']}")
        return state
