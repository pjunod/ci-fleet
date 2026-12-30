"""Push registrations: which phones and tablets want to be told, and what became of telling them.

The collector sends nothing itself (docs/mobile/PLAN.md D6). It keeps, beside
the coordination ledger in its database:

- a row per device an operator registered (``POST /api/devices`` with their
  forge token): the platform, the push service's token for it, who registered
  it and the build that did;
- the actions a device asked to hear the end of (``/watch``), with the push
  token of the Live Activity that follows one;
- what ``ci-fleet-notifier`` last said about itself and about each delivery.

A registration returns a **device token**: a secret for that one device, kept
here only as its SHA-256. It lets the device refresh its push token, watch an
action and remove itself, and nothing else; it is not a forge credential and
no fleet control accepts it. So the operator's own token, which the apps keep
behind biometrics, is needed to register and not again when the push service
rotates a token in the background. A device that is registered can be
registered again only by the operator it belongs to.

A registration also records the SHA-256 of the forge token that made it (the
key the collector's operator cache already uses), so ``POST /api/signout``
with that token removes the devices it registered even when the forge has
already deleted the token.

**A registration lapses.** The collector does not keep the forge token, so it
cannot ask the forge about it on its own. It learns what the forge says each
time that token is used here: whenever the operator cache asks the forge
about a token again (at most every five minutes while the token is in use),
the answer is applied to the devices the token registered. An operator
confirmed renews them (``confirmed_at``); a token the forge rejects, or an
operator who may no longer operate the fleet, lapses them at once. A
registration not confirmed for ``DEVICE_VALID`` seconds lapses by itself: an
operator who never uses the token again, or whose token was deleted at the
forge and never tried here, stops being told within that time. A lapsed
device is listed like one whose push token died, with the reason; it is sent
nothing and its device token is refused until its operator registers it
again.

A push token the push service calls dead is dropped: the device stays listed,
marked, until its app registers again. Nothing here is a control and nothing
is journaled; the notifier's ledger records what it sent.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets

PLATFORMS = ("ios", "android")
ENVIRONMENTS = ("production", "development")  # APNs hosts; an Android registration is always "production"
MAX_DEVICES = 32
MAX_WATCHES = 16            # per device
WATCH_SECONDS = 86400       # a watch nobody resolved is forgotten after a day
NOTIFIER_STALE = 120        # seconds without a notifier report before push is called not delivering
DEVICE_VALID = 30 * 86400   # a registration lapses this long after the forge last confirmed its operator
MAX_BODY = 8192
REPORT_MAX_BODY = 65536     # the notifier's report alone: up to REPORT_ROWS deliveries (cifleet/notifier.py REPORT_BYTES)
REPORT_ROWS = 256
DETAIL_CHARS = 300
LAPSED = "its operator's token was not confirmed by the forge; sign in on the device to register it again"
DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")
ACTION_ID = re.compile(r"[0-9a-f]{32}")
APNS_TOKEN = re.compile(r"[0-9a-f]{64,400}")
FCM_TOKEN = re.compile(r"[A-Za-z0-9_:.-]{32,4096}")
OUTCOMES = ("delivered", "failed", "dead")
NOTIFIER_STATES = ("ok", "unavailable")

DDL = (
    """CREATE TABLE IF NOT EXISTS push_devices (
      device_id TEXT PRIMARY KEY, login TEXT NOT NULL,
      platform TEXT NOT NULL CHECK(platform IN ('ios','android')),
      environment TEXT NOT NULL CHECK(environment IN ('production','development')),
      push_token TEXT, name TEXT NOT NULL, app_build TEXT NOT NULL, session TEXT NOT NULL,
      operator_key TEXT NOT NULL, secret_hash TEXT NOT NULL,
      registered_at INTEGER NOT NULL, refreshed_at INTEGER NOT NULL,
      delivery_json TEXT, dead_at INTEGER, dead_reason TEXT, confirmed_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS push_watches (
      device_id TEXT NOT NULL,
      action_id TEXT NOT NULL, activity_token TEXT, created_at INTEGER NOT NULL,
      PRIMARY KEY(device_id, action_id))""",
    """CREATE TABLE IF NOT EXISTS push_notifier (
      role TEXT PRIMARY KEY CHECK(role='notifier'), reported_at INTEGER NOT NULL, status_json TEXT NOT NULL)""",
)


class DeviceError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _check(condition, message, status=400):
    if not condition:
        raise DeviceError(status, message)


def _text(value, name, limit, *, required=False) -> str:
    if value is None and not required:
        return ""
    _check(isinstance(value, str) and len(value) <= limit and value.isprintable() and (value.strip() or not required),
           f"{name} must be printable text of at most {limit} characters")
    return value.strip()


def clip(value, limit: int) -> str:
    """Any value as text a report may carry and a screen may show: printable, on one line, at most
    ``limit`` characters. What a push service or ``curl`` said is cut to fit, never a reason to refuse."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(value or "")).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def push_token(platform: str, value) -> str:
    pattern = APNS_TOKEN if platform == "ios" else FCM_TOKEN
    _check(isinstance(value, str) and pattern.fullmatch(value),
           "push_token must be the token the push service gave this device"
           + (" (lower-case hex)" if platform == "ios" else ""))
    return value


class DeviceRegistry:
    """Registrations, watches and the notifier's reports over the collector database."""

    def __init__(self, operations):
        self.ops = operations
        self.db = operations.db
        with self.ops._transaction():
            for sql in DDL:
                self.db.execute(sql)
            if "confirmed_at" not in [column[1] for column in self.db.execute("PRAGMA table_info(push_devices)")]:
                # A registry from before registrations lapsed: each counts from when it was last registered.
                self.db.execute("ALTER TABLE push_devices ADD COLUMN confirmed_at INTEGER")
                self.db.execute("UPDATE push_devices SET confirmed_at=refreshed_at")

    # -- writes a device makes ---------------------------------------------------

    def register(self, login: str, operator_key: str, body: dict, now: int) -> dict:
        """Register a device or register it again. Answers its public row and a fresh device token; the
        token a device held before stops working, so a re-registered phone has one secret. Only the
        operator a device belongs to registers it again: anyone else revokes it first, which is listed."""
        _check(isinstance(body, dict), "send a JSON object")
        unknown = set(body) - {"device_id", "platform", "environment", "push_token", "name", "app_build", "session"}
        _check(not unknown, "unknown field: " + ", ".join(sorted(unknown)))
        device_id = body.get("device_id")
        _check(isinstance(device_id, str) and DEVICE_ID.fullmatch(device_id),
               "device_id must be 8 to 64 letters, digits and hyphens")
        platform = body.get("platform")
        _check(platform in PLATFORMS, "platform must be ios or android")
        environment = body.get("environment", "production")
        _check(environment in ENVIRONMENTS and (platform == "ios" or environment == "production"),
               "environment must be production or development (development: an iOS build signed for development)")
        token = push_token(platform, body.get("push_token"))
        name = _text(body.get("name"), "name", 64) or ("iPhone or iPad" if platform == "ios" else "Android device")
        build = _text(body.get("app_build"), "app_build", 32)
        session = _text(body.get("session"), "session", 64)
        secret = secrets.token_hex(32)
        with self.ops._transaction():
            known = self.db.execute("SELECT registered_at, login FROM push_devices WHERE device_id=?",
                                    (device_id,)).fetchone()
            _check(not known or known[1] == login,
                   f"this device is registered to {known[1] if known else ''}; they register it again, or revoke it first", 403)
            if not known:
                count = self.db.execute("SELECT COUNT(*) FROM push_devices").fetchone()[0]
                _check(count < MAX_DEVICES, f"{MAX_DEVICES} devices are registered; revoke one first", 409)
            self.db.execute(
                """INSERT INTO push_devices (device_id, login, platform, environment, push_token, name, app_build,
                     session, operator_key, secret_hash, registered_at, refreshed_at, confirmed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(device_id) DO UPDATE SET login=excluded.login, platform=excluded.platform,
                     environment=excluded.environment, push_token=excluded.push_token, name=excluded.name,
                     app_build=excluded.app_build, session=excluded.session, operator_key=excluded.operator_key,
                     secret_hash=excluded.secret_hash, refreshed_at=excluded.refreshed_at,
                     confirmed_at=excluded.confirmed_at, dead_at=NULL, dead_reason=NULL""",
                (device_id, login, platform, environment, token, name, build, session, operator_key, digest(secret),
                 known[0] if known else now, now, now))
            row = self._row(device_id)
        return {"device": public(row, now), "device_token": secret, "created": not known}

    def authenticate(self, device_id: str, secret: str, now: int) -> bool:
        """Whether ``secret`` is that device's token and its registration has not lapsed."""
        with self.ops._transaction(write=False):
            row = self.db.execute("SELECT secret_hash, confirmed_at FROM push_devices WHERE device_id=?",
                                  (device_id,)).fetchone()
        return bool(row) and secrets.compare_digest(row[0], digest(secret)) and not lapsed(row[1], now)

    def operator_seen(self, operator_key: str, confirmed: bool, now: int) -> int:
        """What the forge just said of a token, applied to the devices it registered: confirmed as an
        operator renews them, anything else lapses them now. Answers how many devices that touched."""
        with self.ops._transaction():
            return self.db.execute("UPDATE push_devices SET confirmed_at=? WHERE operator_key=?",
                                   (now if confirmed else 0, operator_key)).rowcount

    def refresh(self, device_id: str, body: dict, now: int) -> dict:
        """The push service gave the device a new token, or the app was updated."""
        _check(isinstance(body, dict) and not set(body) - {"push_token", "app_build", "environment"},
               "send push_token, and app_build or environment if they changed")
        with self.ops._transaction():
            row = self._row(device_id)
            _check(row, "no such device", 404)
            token = push_token(row["platform"], body.get("push_token"))
            environment = body.get("environment", row["environment"])
            _check(environment in ENVIRONMENTS and (row["platform"] == "ios" or environment == "production"),
                   "environment must be production or development")
            build = _text(body.get("app_build"), "app_build", 32) or row["app_build"]
            self.db.execute("""UPDATE push_devices SET push_token=?, environment=?, app_build=?, refreshed_at=?,
                               dead_at=NULL, dead_reason=NULL WHERE device_id=?""",
                            (token, environment, build, now, device_id))
            return {"device": public(self._row(device_id), now)}

    def watch(self, device_id: str, body: dict, now: int) -> dict:
        """Tell this device when the action is confirmed or ends; ``activity_token`` is the push token of the
        Live Activity following it. ``watch: false`` stops. Repeating a watch refreshes it."""
        _check(isinstance(body, dict) and not set(body) - {"action_id", "activity_token", "watch"},
               "send action_id, and activity_token for a Live Activity")
        action_id = body.get("action_id")
        _check(isinstance(action_id, str) and ACTION_ID.fullmatch(action_id), "action_id must be an action's ID")
        wanted = body.get("watch", True)
        _check(isinstance(wanted, bool), "watch must be true or false")
        activity = body.get("activity_token")
        _check(activity is None or isinstance(activity, str) and APNS_TOKEN.fullmatch(activity),
               "activity_token must be the Live Activity's push token (lower-case hex)")
        with self.ops._transaction():
            row = self._row(device_id)
            _check(row, "no such device", 404)
            _check(activity is None or row["platform"] == "ios", "only an iOS device has a Live Activity")
            if not wanted:
                self.db.execute("DELETE FROM push_watches WHERE device_id=? AND action_id=?", (device_id, action_id))
                return {"watching": False, "action_id": action_id}
            self.db.execute("DELETE FROM push_watches WHERE created_at<?", (now - WATCH_SECONDS,))
            known = self.db.execute("SELECT activity_token FROM push_watches WHERE device_id=? AND action_id=?",
                                    (device_id, action_id)).fetchone()
            if not known:
                count = self.db.execute("SELECT COUNT(*) FROM push_watches WHERE device_id=?", (device_id,)).fetchone()[0]
                _check(count < MAX_WATCHES, f"this device already watches {MAX_WATCHES} actions", 409)
            self.db.execute(
                """INSERT INTO push_watches VALUES (?,?,?,?) ON CONFLICT(device_id, action_id) DO UPDATE SET
                   activity_token=COALESCE(excluded.activity_token, push_watches.activity_token)""",
                (device_id, action_id, activity, now))
        return {"watching": True, "action_id": action_id, "live_activity": bool(activity or (known and known[0]))}

    def revoke(self, device_id: str) -> bool:
        with self.ops._transaction():
            self.db.execute("DELETE FROM push_watches WHERE device_id=?", (device_id,))
            return self.db.execute("DELETE FROM push_devices WHERE device_id=?", (device_id,)).rowcount > 0

    def forget_operator(self, operator_key: str) -> int:
        """Remove the devices registered with one forge token (its sign-out)."""
        with self.ops._transaction():
            ids = [row[0] for row in self.db.execute("SELECT device_id FROM push_devices WHERE operator_key=?",
                                                     (operator_key,))]
            for device_id in ids:
                self.db.execute("DELETE FROM push_watches WHERE device_id=?", (device_id,))
                self.db.execute("DELETE FROM push_devices WHERE device_id=?", (device_id,))
        return len(ids)

    # -- the notifier ------------------------------------------------------------

    def report(self, body: dict, now: int) -> dict:
        """The notifier's heartbeat: what it can do, what became of each delivery since its last report, and
        the watches it has finished. A token the push service calls dead is dropped here.

        The report's shape is checked and refused as a whole. A row in it that cannot be used (not a
        delivery, a subject that is not text) is skipped and counted in the answer, so one bad row
        never costs the heartbeat or the rows beside it; a detail is cut to fit, not refused."""
        _check(isinstance(body, dict) and not set(body) - {"schema", "status", "deliveries", "watches_done"},
               "send schema, status, deliveries and watches_done")
        _check(body.get("schema") == 1, "unsupported notifier report schema")
        status = body.get("status")
        _check(isinstance(status, dict) and set(status) <= {"apns", "fcm", "version"}, "status names apns and fcm")
        services = {}
        for service in ("apns", "fcm"):
            said = status.get(service)
            _check(isinstance(said, dict) and said.get("state") in NOTIFIER_STATES and set(said) <= {"state", "detail"},
                   f"status.{service} needs a state: ok or unavailable")
            services[service] = {"state": said["state"], "detail": clip(said.get("detail"), DETAIL_CHARS)}
        deliveries = body.get("deliveries") or []
        done = body.get("watches_done") or []
        _check(isinstance(deliveries, list) and len(deliveries) <= REPORT_ROWS
               and isinstance(done, list) and len(done) <= REPORT_ROWS,
               f"at most {REPORT_ROWS} deliveries and {REPORT_ROWS} finished watches a report")
        dropped = skipped = 0
        with self.ops._transaction():
            self.db.execute(
                """INSERT INTO push_notifier VALUES ('notifier',?,?) ON CONFLICT(role) DO UPDATE SET
                   reported_at=excluded.reported_at, status_json=excluded.status_json""",
                (now, json.dumps(dict(services, version=clip(status.get("version"), 32)))))
            for delivery in deliveries:
                subject = delivery.get("subject", "") if isinstance(delivery, dict) else None
                if not (isinstance(delivery, dict) and delivery.get("outcome") in OUTCOMES
                        and delivery.get("channel") in ("alert", "activity")
                        and isinstance(delivery.get("device_id"), str) and type(delivery.get("at")) is int
                        and isinstance(subject, str) and len(subject) <= 64 and subject.isprintable()):
                    skipped += 1
                    continue
                device_id = delivery["device_id"]
                said = {"at": delivery["at"], "channel": delivery["channel"], "outcome": delivery["outcome"],
                        "subject": subject.strip(), "detail": clip(delivery.get("detail"), DETAIL_CHARS)}
                if delivery["channel"] == "activity":
                    if delivery["outcome"] == "dead" and ACTION_ID.fullmatch(said["subject"]):
                        self.db.execute("UPDATE push_watches SET activity_token=NULL WHERE device_id=? AND action_id=?",
                                        (device_id, said["subject"]))
                    continue  # a Live Activity's updates are not the device's delivery record
                self.db.execute("UPDATE push_devices SET delivery_json=? WHERE device_id=?", (json.dumps(said), device_id))
                if delivery["outcome"] == "dead":
                    dropped += self.db.execute(
                        """UPDATE push_devices SET push_token=NULL, dead_at=?, dead_reason=?
                           WHERE device_id=? AND push_token IS NOT NULL""",
                        (now, said["detail"] or "the push service no longer knows this device", device_id)).rowcount
            for item in done:
                if not (isinstance(item, dict) and isinstance(item.get("device_id"), str)
                        and isinstance(item.get("action_id"), str)):
                    skipped += 1
                    continue
                self.db.execute("DELETE FROM push_watches WHERE device_id=? AND action_id=?",
                                (item["device_id"], item["action_id"]))
        return {"ok": True, "dropped_tokens": dropped, "skipped": skipped}

    # -- reads -------------------------------------------------------------------

    def _row(self, device_id):
        cursor = self.db.execute("SELECT * FROM push_devices WHERE device_id=?", (device_id,))
        found = cursor.fetchone()
        return dict(zip((column[0] for column in cursor.description), found)) if found else None

    def _rows(self):
        cursor = self.db.execute("SELECT * FROM push_devices ORDER BY registered_at, device_id")
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def notifier(self):
        row = self.db.execute("SELECT reported_at, status_json FROM push_notifier").fetchone()
        return {"reported_at": row[0], **json.loads(row[1])} if row else None

    def view(self, now: int, *, configured: bool) -> dict:
        """What More → Devices and Notifications show: every device without its secrets, and whether push
        is delivering. Served to readers, like the claims and the audit log."""
        with self.ops._transaction(write=False):
            rows, notifier = self._rows(), self.notifier()
            watches = dict(self.db.execute("SELECT device_id, COUNT(*) FROM push_watches GROUP BY device_id").fetchall())
        devices = [dict(public(row, now), watching=watches.get(row["device_id"], 0)) for row in rows]
        return {"schema": 1, "devices": devices, "push": health(devices, notifier, now, configured=configured)}

    def work(self, now: int) -> dict:
        """What the notifier needs: each device's push token and each watch (machine route only). A device
        whose registration has lapsed is not among them."""
        with self.ops._transaction(write=False):
            rows = self._rows()
            watches = self.db.execute("""SELECT device_id, action_id, activity_token, created_at FROM push_watches
                                         WHERE created_at>=? ORDER BY created_at, device_id, action_id""",
                                      (now - WATCH_SECONDS,)).fetchall()
        return {"schema": 1,
                "devices": [{"device_id": row["device_id"], "login": row["login"], "platform": row["platform"],
                             "environment": row["environment"], "push_token": row["push_token"],
                             "registered_at": row["registered_at"]}
                            for row in rows if row["push_token"] and not lapsed(row["confirmed_at"], now)],
                "watches": [{"device_id": device, "action_id": action, "activity_token": activity, "created_at": at}
                            for device, action, activity, at in watches]}


def lapsed(confirmed_at: int | None, now: int) -> bool:
    """Whether a registration's operator has gone unconfirmed by the forge for too long (or was refused)."""
    return now - (confirmed_at or 0) > DEVICE_VALID


def public(row: dict, now: int) -> dict:
    """A device as anyone may read it: no push token, no secret, no operator key. A lapsed registration
    reads as a device that cannot be pushed to, since when and why, like one whose push token died."""
    out = {"device_id": row["device_id"], "name": row["name"], "platform": row["platform"],
           "environment": row["environment"], "login": row["login"], "app_build": row["app_build"],
           "session": row["session"], "registered_at": row["registered_at"], "refreshed_at": row["refreshed_at"],
           "has_token": bool(row["push_token"]), "dead_at": row["dead_at"], "dead_reason": row["dead_reason"],
           "last_delivery": json.loads(row["delivery_json"]) if row["delivery_json"] else None}
    if lapsed(row["confirmed_at"], now):
        ended = row["confirmed_at"] + DEVICE_VALID if row["confirmed_at"] else row["refreshed_at"]
        out.update(has_token=False, dead_at=min(now, ended), dead_reason="Registration lapsed: " + LAPSED)
    return out


SERVICE = {"ios": ("apns", "APNs"), "android": ("fcm", "FCM")}


def health(devices: list[dict], notifier: dict | None, now: int, *, configured: bool) -> dict:
    """Whether push is delivering, in one word and one sentence. Pure.

    ``idle``: no device is registered, so there is nothing to deliver. ``delivering``: the notifier is
    reporting and can reach the service of every registered platform, and no device's last delivery
    failed. Anything else is ``not_delivering`` with the reason, and is an attention item."""
    out = {"state": "idle", "detail": "No device is registered for push.", "since": None,
           "configured": configured, "devices": len(devices),
           "notifier": None if notifier is None else {
               "reported_at": notifier["reported_at"], "version": notifier.get("version") or "",
               "apns": notifier["apns"], "fcm": notifier["fcm"]}}
    if not devices:
        return out
    oldest = min(device["registered_at"] for device in devices)
    reasons, since = [], oldest
    if not configured:
        reasons.append("This collector has no notifier credential configured (`notifier_token_file`).")
    elif notifier is None:
        reasons.append("`ci-fleet-notifier` has never reported to this collector.")
    elif now - notifier["reported_at"] > NOTIFIER_STALE:
        since = notifier["reported_at"]
        reasons.append("`ci-fleet-notifier` has stopped reporting to this collector.")
    else:
        since = None
        for platform in PLATFORMS:
            key, label = SERVICE[platform]
            mine = [device for device in devices if device["platform"] == platform]
            if mine and notifier[key]["state"] != "ok":
                reasons.append(f"{label}: {notifier[key]['detail'] or 'unavailable'}.".replace("..", "."))
            failed = [device for device in mine if (device["last_delivery"] or {}).get("outcome") == "failed"]
            if failed and notifier[key]["state"] == "ok":
                last = max(failed, key=lambda device: device["last_delivery"]["at"])
                since = min(since or last["last_delivery"]["at"], last["last_delivery"]["at"])
                reasons.append(f"The last push to {last['name']} failed: "
                               f"{last['last_delivery']['detail'] or 'no reason given'}.".replace("..", "."))
        dead = [device for device in devices if not device["has_token"]]
        if dead and len(dead) == len(devices):
            since = min(device["dead_at"] or now for device in dead)
            reasons.append("No registered device can be pushed to; open the app on one to register it again.")
        if reasons and since is None:
            since = notifier["reported_at"]
    if reasons:
        out.update(state="not_delivering", detail=" ".join(reasons), since=since)
    else:
        out.update(state="delivering", detail="The notifier is reporting and the push services accept its deliveries.")
    return out
