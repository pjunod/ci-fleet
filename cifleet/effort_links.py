"""Read-only Effort connection and pull request attribution."""

from datetime import datetime
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

API_PATH = "/api/integrations/ci-fleet/v1"
CACHE_KEY = "effort-pr-associations-v1"
DECLARATIONS_KEY = "effort-pr-declarations-v1"
REFRESH_SECONDS = 60
MAX_DECLARATIONS = 4096
MAX_RESPONSE = 4 * 1024 * 1024
EFFORT_ID = r"E-[0-9A-F]{10}"
ID_RE = re.compile(EFFORT_ID)
DECLARATION = re.compile(rf"^Effort:[ \t]*({EFFORT_ID})[ \t]*\r?$", re.MULTILINE)
LABEL = re.compile(rf"effort:({EFFORT_ID})")
PR_PATH = re.compile(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pulls/([1-9][0-9]{0,8})")
CONFIDENCE = {"mapped", "ambiguous", "automated", "source-only"}


def declared_ids(body, labels):
    ids = set(DECLARATION.findall(str(body or "")[:65536]))
    ids.update(match[1] for label in labels if (match := LABEL.fullmatch(label)))
    return sorted(ids)[:2]


def origin(value):
    if not isinstance(value, str) or re.search(r"[^!-~]|[\\%]", value):
        raise ValueError("Effort integration requires an HTTP(S) origin")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.path not in ("", "/") or "?" in value or "#" in value or parts.port == 0):
        raise ValueError("Effort integration requires an HTTP(S) origin")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if parts.scheme == "https" else 80
    port = f":{parts.port}" if parts.port and parts.port != default_port else ""
    return f"{parts.scheme}://{host}{port}"


def pr_key(repo, number):
    return f"{repo.lower()}#{number}" if isinstance(repo, str) and type(number) is int else None


def decode(payload, forges, requested):
    if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("pull_requests"), list):
        raise ValueError("Unrecognized Effort response")
    observed_at = payload.get("observed_at")
    if observed_at is not None and (not isinstance(observed_at, str)
                                   or datetime.fromisoformat(observed_at).tzinfo is None):
        raise ValueError("Invalid Effort audit timestamp")
    verified = payload.get("verified_efforts")
    if (not isinstance(verified, list)
            or any(not isinstance(id_, str) or id_ not in requested for id_ in verified)):
        raise ValueError("Invalid Effort verification response")
    result = {}
    for row in payload["pull_requests"]:
        url = urlsplit(row["url"])
        match = PR_PATH.fullmatch(url.path)
        if not match or url.query or url.fragment or origin(f"{url.scheme}://{url.netloc}") not in forges:
            continue
        confidence, ids = row["confidence"], row["efforts"]
        if (not isinstance(confidence, str) or confidence not in CONFIDENCE or not isinstance(ids, list)
                or any(not isinstance(id_, str) or not ID_RE.fullmatch(id_) for id_ in ids)
                or bool(ids) != (confidence == "mapped")):
            raise ValueError("Invalid PR effort association")
        key = pr_key(match[1], int(match[2]))
        item = [confidence, sorted(set(ids))]
        previous = result.get(key)
        if previous is None or previous == item:
            result[key] = item
        elif "ambiguous" in (confidence, previous[0]) or confidence == previous[0] == "mapped":
            result[key] = ["ambiguous", []]
        elif confidence == "mapped" or previous[0] != "mapped" and confidence == "source-only":
            result[key] = item
    return observed_at, result, frozenset(verified)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class EffortLinks:
    def __init__(self, config, store, executor):
        self.store = store
        self.executor = executor
        self.pending = None
        self.next_check = 0
        self.state = "disconnected"
        self.last_success = None
        self.upstream = self.public = self.token_file = self.report_origin = None
        self.forge_scope = config["forge_url"].rstrip("/")
        self.forges = set()
        connection = config.get("effort")
        if connection is not None:
            allowed = {"url", "public_url", "token_file", "forge_origin"}
            if (not isinstance(connection, dict) or set(connection) - allowed
                    or not {"url", "token_file"} <= connection.keys()
                    or not isinstance(connection["token_file"], str) or not connection["token_file"]):
                raise ValueError("effort requires url and token_file, and accepts public_url and forge_origin")
            self.upstream = origin(connection["url"])
            self.public = origin(connection.get("public_url", self.upstream))
            aliases = [connection.get("forge_origin"), self.forge_scope, config.get("forge_public_url")]
            self.forges = {origin(alias) for alias in aliases if alias is not None}
            self.report_origin = origin(next(alias for alias in (aliases[0], aliases[2], aliases[1]) if alias))
            self.token_file = Path(os.path.expandvars(connection["token_file"])).expanduser()
            self.state = "connecting"
        cached = self.read_cache(CACHE_KEY)
        if (not isinstance(cached, dict) or cached.get("forge") != self.forge_scope
                or (self.upstream and (cached.get("origin") != self.upstream
                                      or cached.get("forges") != sorted(self.forges)))):
            cached = {}
        self.observed_at = cached.get("observed_at")
        self.rows = cached.get("rows", {})
        self.cached = cached
        self.verified = frozenset()
        self.declarations_saved = self.read_cache(DECLARATIONS_KEY)
        declarations = self.declarations_saved.get("entries")
        self.declarations = (declarations if self.declarations_saved.get("forge") == self.forge_scope
                             and isinstance(declarations, dict) else {})

    def read_cache(self, key):
        try:
            rows = self.store.meta(key, {}, max_bytes=MAX_RESPONSE)
            return rows if isinstance(rows, dict) else {}
        except (ValueError, sqlite3.Error):
            return {}

    def observe(self, pulls):
        """Keep explicitly declared identities when a PR leaves the open list."""
        fresh = self.declarations.copy()
        for pull in pulls:
            key = pr_key(pull["repo"], pull["number"])
            if key is None:
                continue
            fresh.pop(key, None)
            if pull.get("effort_ids"):
                fresh[key] = pull["effort_ids"]
        if len(fresh) > MAX_DECLARATIONS:
            fresh = dict(list(fresh.items())[-MAX_DECLARATIONS:])
        self.declarations = fresh
        data = {"forge": self.forge_scope, "entries": fresh}
        if self.declarations_saved != data and self.persist(DECLARATIONS_KEY, data):
            self.declarations_saved = data

    def persist(self, key, data):
        try:
            self.store.set_meta(key, data)
            return True
        except sqlite3.Error:
            return False

    def fetch(self, requested, pull_requests):
        try:
            with self.token_file.open("r", encoding="ascii") as stream:
                token = stream.read(128).strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                return "unauthorized", None
        except (OSError, UnicodeError):
            return "unauthorized", None
        opener = build_opener(ProxyHandler({}), NoRedirect())
        request = Request(self.upstream + API_PATH, data=json.dumps({"efforts": sorted(requested), "pr_states": pull_requests}, separators=(",", ":")).encode(),
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with opener.open(request, timeout=4) as response:
                body = response.read(MAX_RESPONSE + 1)
            if len(body) > MAX_RESPONSE:
                raise ValueError("Effort response exceeds limit")
            return "connected", decode(json.loads(body), self.forges, requested)
        except HTTPError as error:
            error.close()
            return ("unauthorized" if error.code in (401, 403) else "unavailable"), None
        except (OSError, HTTPException, ValueError, TypeError, KeyError):
            return "unavailable", None

    def tick(self, now, pulls=()):
        if self.pending is not None and self.pending.done():
            self.state, data = self.pending.result()
            self.pending = None
            if data is not None:
                self.observed_at, self.rows, self.verified = data
                cached = {"forge": self.forge_scope, "origin": self.upstream, "forges": sorted(self.forges),
                          "observed_at": self.observed_at, "rows": self.rows}
                if self.cached != cached and self.persist(CACHE_KEY, cached):
                    self.cached = cached
                self.last_success = now
            else:
                self.verified = frozenset()
        if self.upstream and self.executor is not None and self.pending is None and now >= self.next_check:
            requested = set()
            for ids in reversed(self.declarations.values()):
                if len(ids) == 1:
                    requested.add(ids[0])
                if len(requested) == MAX_DECLARATIONS:
                    break
            report = {}
            for pr in pulls:
                repo, number = pr["repo"], pr["number"]
                items = self.attribution(repo, number)["efforts"]
                if items:
                    url = f"{self.report_origin}/{repo.lower()}/pulls/{number}"
                    report.setdefault(url, {"url": url, "state": pr["state"],
                                            "efforts": [item["id"] for item in items][:16]})
                if len(report) == 1024:
                    break
            self.pending = self.executor.submit(self.fetch, requested, list(report.values()))
            self.next_check = now + REFRESH_SECONDS

    def status(self):
        return {"state": self.state, "last_success": self.last_success, "observed_at": self.observed_at}

    def attribution(self, repo, number):
        key = pr_key(repo, number)
        state, indexed = self.rows.get(key, ("unlinked", []))
        declared = self.declarations.get(key, [])
        if state == "ambiguous" or len(declared) > 1 or (indexed and set(declared) - set(indexed)):
            return {"effort_state": "ambiguous", "efforts": []}
        items = []
        for id_ in indexed or declared:
            item = {"id": id_}
            if self.state == "connected" and (indexed or id_ in self.verified):
                item["url"] = f"{self.public}/#{id_}"
            items.append(item)
        return {"effort_state": "mapped" if items else state, "efforts": items}
