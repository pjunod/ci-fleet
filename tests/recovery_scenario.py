"""The renderings morning with the store pool's guarded recovery in play (docs/mobile/renderings), on a real collector.

    python3 tests/recovery_scenario.py

``Renderings`` leaves ``ci-nonvoter-store`` offline with nothing registered to restart it. This is the same morning
with rack1's owner enrolled and the stopped VM ``api-store-01`` registered as a guarded recovery resource, so the
screens that read plans, actions and capacity have something to show. It builds on ``Renderings`` without editing it:

- rack1's owner reports over the owner protocol (``POST /api/owner/report``) with every agent report, the VM stopped and
  its runner offline, so ``GET /api/recovery/plan`` answers a plan for ``start_vm`` in ``manual`` mode;
- ``store-01`` registers under a canonical UUID, which the guarded registry requires, so the incident's ``plans`` name
  it; the forge feed and the agent reports carry that UUID in place of ``uuid-store-01``;
- at 09:16:02 the operator starts it through ``POST /api/recovery/start`` (the action's ID starts ``7d41e0``); the
  owner is offered the command at 09:16:04, receives and claims it, and at 09:16:09 reports that it asked for the
  boot. Nothing observes the VM running or the runner online, so the action stays unverified and the incident open;
- ``operations.critical_selectors`` names the store selector, and the owner's allowlisted host (rack1) is the one
  physical host ``GET /api/capacity`` can see behind the pool.

Every row still comes from the collector's own routes and ingestion. A plan is only valid while the collector's evidence
stays fresh (15 s, cifleet/recovery.py), so the plan read at ``NOW`` is current for 11 s, not minutes. A start made
through ``/api/recovery/start`` is journalled against its resource; ``/api/incidents/<id>`` lists it with the
incident whose runner the resource restores. rack1's watchdog words its deferral with the figures it had
("3.1 GiB free, 8.0 GiB required"), which the collector passes on as it is. The clock ends pinned at ``NOW`` as it does for ``Renderings``; the one added poll
(09:16:00) and rack1's owner reports are the only reads added to its morning.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [path for path in (str(ROOT), str(ROOT / "tests")) if path not in sys.path]

import renderings_scenario  # noqa: E402
from renderings_scenario import NOW, API, WEBSITE, STORE, Renderings  # noqa: E402
from cifleet import action_protocol as wire  # noqa: E402
from cifleet.collector import Collector  # noqa: E402

AGENT, HOST, PRINCIPAL = "rack1-owner", "rack1", "rack1-owner"
TOKEN = "rack1-owner-fixture-token-4e1f9c2a7b3d"
BOOT = "7c0e5d2a-93b1-4f68-a2d4-1e8b6c3f9a05"
VM = {"uuid": "2d94e7b1-5a30-4c6f-8b12-9f0a3e6d7c48", "generation": "b3a81f05-6d2c-4e97-90a4-5c7e1d2f8b36",
      "name": "api-store-01"}
STORE_UUID = "6f1c2a40-3d9b-4e57-8a10-2b7c9d5e4f31"
RESOURCE_ID = "c4a7f1e08b2d4936a5d0e7f31b9c6a28"
WATCHDOG = "5e" * 32
SERVICE_UNIT = "forgejo-runner-store-01.service"
REVIEWED = {"id": "a1" * 16, "sha256": "a1" * 32}
LEGACY_UUID = "uuid-store-01"
DEFERRED = "api-store-01: insufficient host memory: 3.1 GiB free, 8.0 GiB required"


def hexdigest(value):
    return hashlib.sha256(value).hexdigest()


class _Collector(Collector):
    """The forge's registration of ``store-01`` carries a canonical UUID; agents report it under the same one."""

    def accept_report(self, report):
        for entry in report.get("runners", ()):
            if entry.get("uuid") == LEGACY_UUID:
                entry["uuid"] = STORE_UUID
        return super().accept_report(report)


def _enrolment(folder):
    """The collector's owner and recovery configuration, with the private files it loads them from."""
    token_file = Path(folder) / "rack1-owner.token"
    token_file.write_text(TOKEN)
    owner = {"principal": PRINCIPAL, "agent_id": AGENT, "host_id": HOST, "generation": 1,
             "resources": [{"uuid": VM["uuid"], "generation": VM["generation"]}], "token_file": str(token_file)}
    binding = wire.OwnerBinding.parse(
        {k: owner[k] for k in ("principal", "agent_id", "host_id", "generation", "resources")})
    entry = {"resource_id": RESOURCE_ID, "owner": PRINCIPAL, "resource": VM, "runner_uuid": STORE_UUID,
             "service_unit": SERVICE_UNIT, "registration_file": "/var/lib/forgejo-runner/store-01/.runner",
             "runner_config_file": "/etc/forgejo-runner/store-01.yml", "capacity": 1,
             "scope": {"kind": "org", "value": "acme"}, "labels": ["self-hosted", STORE[0]],
             "repositories": [API, WEBSITE], "incus_member": HOST, "watchdog_sha256": WATCHDOG}
    mapping = {k: entry[k] for k in (
        "resource_id", "owner", "resource", "runner_uuid", "service_unit", "registration_file", "runner_config_file",
        "capacity", "scope", "repositories", "incus_member", "watchdog_sha256")}
    mapping.update(owner_binding=binding.wire(), labels=sorted(entry["labels"]), owner_contract_version=2,
                   mutator_contract_version=1)
    proof = {"schema_version": 1, "mapping_hash": wire.digest(mapping), "decision": "qualified", "non_production": True,
             "reviewed_by": "fixture-review", "reviewed_at": NOW - 3 * 86400, "valid_until": NOW + 30 * 86400,
             "deployment_evidence": REVIEWED, "live_evidence": REVIEWED}
    raw = wire.encoded(proof).encode()
    qualification = Path(folder) / "store-01-review.json"
    qualification.write_bytes(raw)
    qualification.chmod(0o600)
    token_file.chmod(0o600)
    entry.update(qualification_file=str(qualification), qualification_sha256=hexdigest(raw))
    return {"guarded_owners": [owner], "recovery_resources": [entry], "supervisor": {"mode": "manual"},
            "operations": {"critical_selectors": [{"repo": API, "labels": STORE}]}}


class Recovery(Renderings):
    """``Renderings`` plus rack1's owner, the registered store VM, the operator's start and the owner's receipt."""

    def __init__(self, *, port=0):
        self.private = TemporaryDirectory()
        self.owner_sequence, self.owner_seen, self.recovered = 0, [], None
        enrolment = _enrolment(self.private.name)

        class Configured(_Collector):
            def __init__(collector, config, **kwargs):
                super().__init__(dict(config, **enrolment), **kwargs)

        with mock.patch.object(renderings_scenario, "Collector", Configured):
            try:
                super().__init__(port=port)
            except BaseException:
                self.private.cleanup()
                raise

    # -- the owner protocol ---------------------------------------------------------------------
    def _owner(self, path, payload):
        request = Request(self.base + path, data=json.dumps(payload).encode(),
                          headers={"Authorization": "Bearer " + TOKEN})
        try:
            with urlopen(request, timeout=10) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                raise RuntimeError(f"owner {path} failed: {error.code} {error.read().decode()}") from None

    def _frame(self, *, receipts=()):
        """One owner report, as cifleet/agent_actions.py builds it from the VM's state and the watchdog's service."""
        running = VM["name"] not in self.stopped_vms
        self.owner_sequence += 1
        report = {"protocol_version": 2, "agent_id": AGENT, "host_id": HOST, "role": "host", "owner_generation": 1,
                  "boot_id": BOOT, "sequence": self.owner_sequence, "complete": True,
                  "resources": [dict(VM, state="running" if running else "stopped", paused=False, intent_version=0)],
                  "capabilities": ["commands_v2", "terminal_disposition_v1"], "receipts": list(receipts),
                  "ack_seen": [],
                  "disposition_seen": self.owner_seen,
                  "executor": {"watchdog_sha256": WATCHDOG, "owner_contract_version": 2, "identity_admission": 1,
                               "durable_inflight": True, "code_hash_guard": True,
                               "services": [{"resource_id": RESOURCE_ID, "contract_hash": self._contract().revision,
                                             "resource_uuid": VM["uuid"], "service_unit": SERVICE_UNIT,
                                             "runner_uuid": STORE_UUID,
                                             "service_state": "active" if running else "not_running",
                                             "registration_matches": running, "capacity": 1 if running else None,
                                             "backoff_until": 0, "owner_record": None}]}}
        response = self._owner("/api/owner/report", report)
        self.owner_seen = [{k: item[k] for k in ("disposition_id", "command_id", "version")}
                           for item in response.get("dispositions", ())]
        return response

    def _contract(self):
        return self.collector.recovery_registry.resources[RESOURCE_ID]

    def _receipt(self, command, state, result=None, event_id="0" * 32):
        keys = ("command_id", "action_id", "request_hash", "authority", "resource", "resource_fence")
        return {k: command[k] for k in keys} | {
            "event_id": event_id, "owner_generation": 1, "state": state, "result": result or {}}

    # -- the hooks into the renderings morning -------------------------------------------------
    def _forge(self):
        super()._forge()
        for runner in self.collector.runners:
            if runner["uuid"] == LEGACY_UUID:
                runner["uuid"] = STORE_UUID

    def _report(self, host, *, role="host", agent=None):
        if host == HOST and self.watchdog.get(HOST, {}).get("deferred"):
            self.watchdog[HOST]["deferred"] = [DEFERRED]  # the watchdog's wording once it names its figures
        response = super()._report(host, role=role, agent=agent)
        if host == HOST and role == "host":
            self._frame()
        return response

    def _job(self, job_id, *args, **kwargs):
        super()._job(job_id, *args, **kwargs)
        if job_id == 87:  # the last job to arrive before the operator acts
            self._restore()

    def _scaler(self):
        self._frame()  # rack1's owner reports with the last poll, so its evidence is as fresh as the forge's
        super()._scaler()

    def _restore(self):
        """09:16:00 a poll; 09:16:02 the operator starts the store VM; 09:16:04 it is offered; 09:16:09 it reports."""
        at = lambda seconds_ago: setattr(self, "now", NOW - seconds_ago)
        at(120)
        self._poll()
        at(119)
        status, plan = self.call(f"/api/recovery/plan?resource_id={RESOURCE_ID}")
        if status != 200 or not plan["eligible"]:
            raise RuntimeError(f"seeding the recovery plan failed: {status} {plan}")
        at(118)
        started = self._ok("/api/recovery/start",
                           {"resource_id": RESOURCE_ID, "plan_hash": plan["plan_hash"],
                            "precondition": plan["precondition"],
                            "valid_until": plan["valid_until"], "authorization_seconds": 60,
                            "request_id": f"{7:032x}", "reason": "restore the store pool"}, prefix="7d41e0")
        at(116)
        command = self._frame()["commands"][0]
        at(115)
        self._frame(receipts=[self._receipt(command, "received", event_id="1" * 32)])
        precondition = self.collector.store.delivery.resource_state(
            self.collector.owner_registry.owners[PRINCIPAL], VM["uuid"], int(self.now))["precondition"]
        self._owner("/api/owner/claim", {"protocol_version": 2, "request_id": self.ids.token_hex(16),
                                         "command_id": command["command_id"], "command_hash": wire.digest(command),
                                         "authority": command["authority"], "owner_generation": 1, "boot_id": BOOT,
                                         "sequence": self.owner_sequence, "resource_fence": command["resource_fence"],
                                         "precondition": precondition})
        at(111)
        outcome = {"host": HOST, "owner_contract": 2, "operation": "start_vm", "outcome": "started",
                   "resource": command["resource"], "observed_resource": command["resource"],
                   "command_id": command["command_id"], "command_hash": wire.digest(command),
                   "owner_code_hash": WATCHDOG, "external_submission_started": True,
                   "detail": {"recovered": ["api-store-01: VM start requested"], "errors": [], "deferred": []}}
        result = wire.owner_outcome(outcome, command, WATCHDOG, HOST)
        self._frame(receipts=[self._receipt(command, "owner_reported", {"owner_result": result}, "2" * 32)])
        self.recovered = started["action_id"]

    def close(self):
        try:
            super().close()
        finally:
            self.private.cleanup()


def _selfcheck():
    scenario = Recovery()
    try:
        _, operations = scenario.call("/api/operations")
        incident = next(item for item in operations["incidents"] if item["kind"] == "pool_offline"
                        and item["scope"].get("repo") == API and item["resource"]["labels"] == STORE)
        _, detail = scenario.call(f"/api/incidents/{incident['incident_id']}")
        action_id = scenario.recovered
        _, plan = scenario.call(f"/api/recovery/plan?resource_id={RESOURCE_ID}")
        _, action = scenario.call(f"/api/actions/{action_id}")
        action = action["action"]
        _, journal = scenario.call(f"/api/journal?action_id={action_id}")
        _, capacity = scenario.call("/api/capacity")
        pool = next(row for row in capacity["items"] if row["repo"] == API and row["labels"] == STORE)
        summary = {"incident": incident["lifecycle"], "plans": detail["plans"], "actions": detail["actions"],
                   "plan": {"operation": plan["operation"], "mode": plan["mode"], "eligible": plan["eligible"],
                            "refusals": plan["refusals"], "valid_for": plan["valid_until"] - NOW},
                   "action": {"state": action["state"], "verification": action["verification"]},
                   "journal": [[event["kind"], event["observed_at"] - NOW]
                               for event in sorted(journal["events"], key=lambda e: e["seq"])],
                   "known_physical_hosts": pool["known_physical_hosts"]}
        print(json.dumps(summary, separators=(",", ":")))
    finally:
        scenario.close()


if __name__ == "__main__":
    _selfcheck()
