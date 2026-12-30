"""The collector's side of brokered SSH access: the agent exchange, the routes and readiness.

``cifleet/access.py`` holds the ledger, the CA signer and the pure readiness
rules; this module feeds them the collector's snapshot and agent reports, and
answers ``/api/access`` (readiness), ``/api/access/grants``, and the writes
under ``/api/access/``. See docs/OPERATIONS.md.
"""
from __future__ import annotations

import re
import sqlite3
import urllib.parse

from . import access, claims_api, fleet
from .operations_store import OperationsError

REVOKE = re.compile(r"/api/access/grants/([0-9a-f]{32})/revoke")
STALE = 120  # an access report older than this cannot say what a host applies now


def known_hosts(collector) -> set[str]:
    snapshot = collector.snapshot or {}
    return {h["name"] for h in snapshot.get("hosts") or [] if not h.get("cloud")}


def host_of(collector, report: dict, stored: dict | None = None, snapshot: dict | None = None) -> str:
    """The collector's name for the host an agent report comes from (claims name hosts the same way)."""
    stored = stored or collector.host_names or {}
    names = claims_api.host_names(snapshot or collector.snapshot or {})
    reported = str(report.get("host") or report.get("agent") or "")
    # Before its agent has reported, a snapshot may name the host without this spelling, or not have it at all.
    alias = fleet.host_alias(reported, collector.hosts if isinstance(collector.hosts, dict) else {})
    known = names.get(reported.lower()) or names.get(alias.lower())
    return (known or fleet.host_name(alias, stored.get(alias) or [reported]))[:64]


def agent_exchange(collector, report: dict, now: int) -> dict | None:
    """Take a host report's ``access`` section and answer with what that host should apply.

    With the ledger unreadable the reply carries no ``access``, and the agent keeps what it last applied.
    """
    if report.get("role", "host") != "host":
        return None
    stored = collector.host_names  # before the snapshot: names stored with the first poll's come after it
    snapshot = collector.snapshot
    if not snapshot:
        return None  # until the first snapshot names hosts, a report would be filed under a spelling no claim uses
    if stored is None and not snapshot.get("runners"):
        return None  # a first start that has not read the runners: a host may yet get the name its grants are under
    host = host_of(collector, report, stored, snapshot)
    if not access.HOST.fullmatch(host or "-"):
        return None
    ledger = collector.store.access
    try:
        if "access" in report:
            ledger.ingest(host, report["access"], now)
        return access.desired(ledger.modes(), host, ledger.principals_for(host, now))
    except (OperationsError, sqlite3.Error):
        return None


def agent_read(collector, body, now: int) -> dict:
    """``POST /api/agent/access``: what a host should apply, for its access sync (docs/OPERATIONS.md).

    ``ci-fleet-access-sync`` asks with the shared agent token, as ``/api/agent`` does, and names its host. It is
    read-only: it files no report (a report would replace the agent's own access report, sessions included) and
    takes no ``access`` section. With the ledger unreadable, or before the first snapshot, the answer has no
    ``access`` and the host keeps what it last applied.
    """
    if not isinstance(body, dict) or set(body) - {"agent", "host"}:
        raise ValueError("an access read names only agent and host")
    host = body.get("host")
    if type(host) is not str or not 0 < len(host) <= 128:
        raise ValueError("an access read needs host")
    agent = body.get("agent", host)
    if type(agent) is not str or len(agent) > 128:
        raise ValueError("invalid agent")
    desired = agent_exchange(collector, {"agent": agent, "host": host, "role": "host"}, now)
    return {} if desired is None else {"access": desired}


def denied_fingerprints(collector) -> frozenset:
    """The shared and break-glass keys hosts reported: never certified."""
    states = collector.store.access.host_states()
    return frozenset(f for s in states.values() for f in (s.get("checks") or {}).get("denied_fingerprints") or ())


def host_ready(collector, now: int):
    """``host -> why its sshd cannot take a brokered certificate, "" when it can, or None when unknown``.

    Judged only from the host's own recent access report: a host that never reported, whose report is older
    than STALE (or was restored after a collector restart), or whose agent has not run its checks yet is
    unknown, and its grant is issued with a warning instead of refused.
    """
    signer = collector.access_signer
    ca = None if signer.unavailable() else signer.fingerprint()
    states = collector.store.access.host_states()  # read before the grant's transaction holds the store lock

    def check(host: str):
        state = states.get(host)
        if state is None or now - state.get("received_at", 0) > STALE or not (state.get("checks") or {}).get("at"):
            return None
        if not state.get("installed"):
            return "brokered access is not installed there (deploy/install agent --access)"
        if ca and ca not in (state.get("checks") or {}).get("ca_fingerprints", []):
            return "its sshd does not trust the coordinator's current CA (not installed with it, or the CA changed)"
        return ""
    return check


def controller_holder(collector, now: int) -> dict | None:
    """The live controller's holder ``{login, harness, session, effort}``, or None while the role is vacant."""
    role = collector.store.controller.role(now)["role"]
    return role["holder"] if role["state"] == "held" else None


def status(collector, now: int) -> dict:
    ledger = collector.store.access
    grants = ledger.view(now)["active"]
    signer = collector.access_signer
    reason = signer.unavailable()
    hosts = known_hosts(collector)
    states = ledger.host_states()
    if hosts:  # a stored report under a name the collector no longer uses (an alias, a retired host) is not a host
        states = {name: state for name, state in states.items() if name in hosts}
    return access.readiness(modes=ledger.modes(), hosts=sorted(hosts), states=states,
                            logins=ledger.logins_since(now - access.LOGIN_WINDOW), checks=ledger.break_glass_checks(),
                            grants=grants, ca_fingerprint=None if reason else signer.fingerprint(), signing=reason,
                            now=now, stale=STALE)


def grants_view(collector, now: int, history: int) -> dict:
    ledger = collector.store.access
    value = ledger.view(now, history=history)
    states = ledger.host_states()
    for grant in value["active"]:
        grant["open_connections"] = access.open_connections(states, grant)
    return value


def get(collector, path: str, query: str, now: int) -> tuple[int, dict]:
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    try:
        if set(params) - {"history"} or any(len(v) != 1 for v in params.values()):
            raise access.AccessError(400, "the only parameter is history")
        history = params.get("history", ["0"])[0]
        history = int(history) if history.isdigit() and len(history) <= 3 else -1
        if path == "/api/access":
            return 200, status(collector, now)
        if path == "/api/access/grants":
            return 200, grants_view(collector, now, history)
        return 404, {"error": "unknown access route"}
    except access.AccessError as error:
        return error.status, {"error": str(error)}


def post(collector, path: str, actor: str, body: dict, now: int) -> tuple[int, dict]:
    ledger = collector.store.access
    try:
        if path == "/api/access/grants":
            result = ledger.grant(actor, body, collector.access_conf, collector.access_signer, now,
                                  denied=denied_fingerprints(collector), host_ready=host_ready(collector, now))
            return 200, result
        match = REVOKE.fullmatch(path)
        if match:
            return 200, ledger.revoke(match[1], actor, body, now, controller=controller_holder(collector, now))
        if path == "/api/access/mode":
            return 200, ledger.set_mode(actor, body, now, known_hosts=known_hosts(collector) or None)
        if path == "/api/access/break-glass":
            return 200, ledger.record_break_glass(actor, body, now, known_hosts=known_hosts(collector) or None)
        return 404, {"error": "unknown access route"}
    except access.AccessError as error:
        return error.status, {"error": str(error)}
