"""A reversible, same-ledger change to reviewed background wait thresholds."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
from time import time

from . import vm_fairness


def thresholds(config):
    comparable = deepcopy(config)
    placement = comparable["placement"]
    entries = placement["policies"] if "policies" in placement else [placement["policy"]]
    values = [entry.pop("fair_wait_seconds", None) for entry in entries]
    # JSON distinguishes true from 1, unlike Python dictionary equality.
    return json.dumps(comparable, sort_keys=True), values


def require_no_executor_units():
    # systemd-run submits synchronously under the scheduler tick lock. Even a
    # unit which has not entered attempt_execution yet must exclude migration.
    try:
        result = subprocess.run(["systemctl", "--system", "--no-pager", "--plain", "--no-legend",
                                 "list-units", "--all", "ci-fleet-attempt-*.service"],
                                capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("cannot query the system manager for Firecracker executor units") from None
    if result.returncode or result.stdout.strip() or result.stderr.strip():
        raise RuntimeError("cannot verify absence of all Firecracker executor units")


def migrate(old, new, old_config, new_config, client):
    before, old_thresholds = thresholds(old_config)
    after, new_thresholds = thresholds(new_config)
    if before != after or old_thresholds == new_thresholds or old.binding == new.binding:
        raise ValueError("migration must change only background fair_wait_seconds")
    ledger = old.ledger
    if ledger.path != new.ledger.path:
        raise ValueError("migration requires the same lease ledger")
    with old.tick_lock(), ledger.exclusive_execution(wait=False), closing(ledger._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        old.load(db)
        if any(row["enrolled"] and row["enabled"] and not row["drain"] for row in old.flags.values()):
            raise RuntimeError("hold admission on every enrolled host before migration")
        if db.execute("SELECT 1 FROM vm_leases WHERE phase!='released' LIMIT 1").fetchone():
            raise RuntimeError("scheduler migration requires zero unreleased leases")
        if db.execute("SELECT 1 FROM fleet_scheduler_admission LIMIT 1").fetchone():
            raise RuntimeError("scheduler migration found an unresolved admission")
        require_no_executor_units()
        remote = client.collector_generation(require_controller=True)
        if any(type(value) is not int or not 0 <= value < 2**63 - 1 for value in (old.generation, remote)):
            raise ValueError("cannot advance scheduler generation")
        enrolled = [name for name, flags in old.flags.items() if flags["enrolled"]]
        if enrolled:
            observations = old.observe()
            if any(not old.verified(name, observations) or old.workers[name].empty_verified is not True
                   for name in enrolled):
                raise RuntimeError("each enrolled owner must freshly verify its slot is empty")
        generation = max(old.generation, remote) + 1
        db.execute("""CREATE TABLE IF NOT EXISTS fleet_fair_migrations (
            generation INTEGER PRIMARY KEY, created INTEGER NOT NULL, old_binding TEXT NOT NULL,
            new_binding TEXT NOT NULL, old_thresholds TEXT NOT NULL, new_thresholds TEXT NOT NULL,
            previous_waits TEXT NOT NULL, previous_hosts TEXT NOT NULL)""")
        vm_fairness.initialize(db)
        waits = db.execute("SELECT * FROM fleet_fair_wait ORDER BY policy,attempt").fetchall()
        hosts = db.execute("SELECT * FROM fleet_fair_host ORDER BY host").fetchall()
        db.execute("INSERT INTO fleet_fair_migrations VALUES (?,?,?,?,?,?,?,?)",
                   (generation, int(time()), old.binding, new.binding, json.dumps(old_thresholds),
                    json.dumps(new_thresholds), json.dumps(waits), json.dumps(hosts)))
        # A new policy starts its own verified wait clocks. Keep the preceding
        # evidence in the transition record, including when reverting.
        db.execute("DELETE FROM fleet_fair_scan")
        db.execute("DELETE FROM fleet_fair_wait")
        db.execute("DELETE FROM fleet_fair_host")
        db.execute("UPDATE fleet_scheduler SET binding=?,generation=? WHERE singleton=1",
                   (new.binding, generation))
        new.load(db)
        return {"status": "fairness_migrated", "generation": generation,
                "old_binding": old.binding, "new_binding": new.binding}


BRIX2_BASE = Path("/var/lib/ci-fleet-firecracker-worker8")
BRIX2_CONFIG = BRIX2_BASE / "controller/fleet-managed-13-fair-900.json"
BRIX2_LEDGER = BRIX2_BASE / "controller/managed-ledger-13/leases.sqlite"
BRIX2_POLLER = "ci-fleet-worker8-poller"
CREDIT_AUDIT = """CREATE TABLE IF NOT EXISTS fleet_fair_credit_migrations (
    id TEXT PRIMARY KEY,generation INTEGER NOT NULL UNIQUE,manifest TEXT NOT NULL,
    prior TEXT NOT NULL,result TEXT NOT NULL,created INTEGER NOT NULL)"""
CREDIT_TABLES = ("fleet_fair_wait", "fleet_fair_host", "fleet_fair_scan", "fleet_fair_credit_migrations")


def _credit_schema(db):
    # Rebuilding a referenced table can modify dependent rows, even with the
    # same final CREATE statement. Reject external foreign keys before DDL.
    for table, target in db.execute("""SELECT s.name,f."table" FROM sqlite_schema AS s
        JOIN pragma_foreign_key_list(s.name) AS f WHERE s.type='table'"""):
        # Updating fleet_scheduler.generation can also cascade to another table.
        if target.lower() == "fleet_scheduler" or (table.lower() not in CREDIT_TABLES and target.lower() in CREDIT_TABLES):
            raise RuntimeError("external foreign key depends on FairWait schema")
    result = []
    for kind, name, table, sql in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"):
        if kind == "trigger" and table.lower() == "fleet_scheduler":
            raise RuntimeError("unexpected trigger on scheduler generation update")
        normalized = " ".join(sql.lower().split()) if sql else None
        if (table.lower() in CREDIT_TABLES or (kind in ("view", "trigger") and normalized
                                               and any(t in normalized for t in CREDIT_TABLES))):
            result.append((kind, name, table, normalized))
    return result


def _require_schema(db, current):
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.execute(vm_fairness.LEGACY_WAIT_TABLE)
        reference.execute(vm_fairness.HOST_TABLE)
        reference.execute(CREDIT_AUDIT)
        if current:
            vm_fairness.upgrade_wait_credit(reference)
        if _credit_schema(db) != _credit_schema(reference):
            raise RuntimeError("unexpected FairWait source schema or dependent object")


def require_fenced_poller(poller):
    # This operator envelope is qualified for the Brix2 system units only.
    if poller != BRIX2_POLLER:
        raise ValueError("FairWait credit migration requires the Brix2 poller")
    service = poller + ".service"
    timer = poller + ".timer"
    base = Path("/etc/systemd/system")
    for unit, fields in ((timer, {"Triggers": service, "DropInPaths": "", "UnitFileState": "disabled"}),
                         (service, {"MainPID": "0", "DropInPaths": str(base / (service + ".d/20-managed-scheduler.conf"))})):
        expected = dict(fields, Id=unit, LoadState="loaded", ActiveState="inactive", NeedDaemonReload="no",
                        FragmentPath=str(base / unit))
        keys = list(expected) + (["ExecStart"] if unit == service else [])
        result = subprocess.run(["systemctl", "--system", "show", "--all", "--property=" + ",".join(keys), unit],
                                capture_output=True, text=True, timeout=10, check=True)
        props = dict(line.split("=", 1) for line in result.stdout.splitlines())
        if unit == service:
            execution = props.pop("ExecStart", "")
            # The release directory may change across the forward/inverse switch.
            # Require a single effective argv, the approved interpreter and config.
            argv = re.findall(r"argv\[\]=([^;]*) ;", execution)
            command = (re.escape(str(BRIX2_BASE / "python/bin/python3")) + r" -E -s -B "
                       + re.escape(str(BRIX2_BASE)) + r"/source[.A-Za-z0-9_-]*/ci-fleet firecracker --config "
                       + re.escape(str(BRIX2_CONFIG)) + " poll")
            paths = re.findall(r"\{ path=([^;]*) ;", execution)
            if paths != [str(BRIX2_BASE / "python/bin/python3")] or len(argv) != 1 or not re.fullmatch(command, argv[0]):
                raise RuntimeError("effective poller does not serve the pinned FairWait configuration")
        if result.stderr or props != expected:
            raise RuntimeError("FairWait schema transition requires its loaded, fenced Brix2 units")
    require_no_executor_units()
    pending = subprocess.run(["systemctl", "--system", "--no-pager", "--plain", "--no-legend", "list-jobs"],
                             capture_output=True, text=True, timeout=10, check=True)
    if pending.stderr:
        raise RuntimeError("could not verify pending systemd work")
    for row in pending.stdout.splitlines():
        fields = row.split()
        if (len(fields) < 2 or fields[1] in (poller + ".timer", poller + ".service")
                or fields[1].startswith("ci-fleet-attempt-")):
            raise RuntimeError("pending systemd work prevents the schema transition")


def _credit_manifest(plan):
    fields = {"id", "direction", "binding", "generation", "device", "inode", "drains", "poller"}
    if isinstance(plan, dict) and plan.get("direction") == "downgrade":
        fields.add("reverses")
    if (not isinstance(plan, dict) or set(plan) != fields
            or not isinstance(plan["id"], str) or not re.fullmatch("[0-9a-f]{32}", plan["id"])
            or plan["direction"] not in ("upgrade", "downgrade")
            or not isinstance(plan["binding"], str) or not re.fullmatch("[0-9a-f]{64}", plan["binding"])
            or plan["poller"] != BRIX2_POLLER
            or any(type(plan[k]) is not int or not 0 < plan[k] < 2**63-1 for k in ("generation", "device", "inode"))
            or not isinstance(plan["drains"], list) or not plan["drains"]):
        raise ValueError("invalid FairWait schema transaction manifest")
    if plan["direction"] == "downgrade" and (not isinstance(plan["reverses"], str)
                                                  or not re.fullmatch("[0-9a-f]{32}", plan["reverses"])):
        raise ValueError("inverse requires its exact earlier schema upgrade ID")
    for command in plan["drains"]:
        if (not isinstance(command, dict) or set(command) != {"id", "action", "host", "generation"}
                or command["action"] != "drain" or not isinstance(command["host"], str)
                or not isinstance(command["id"], str) or not re.fullmatch("[0-9a-f]{32}", command["id"])
                or type(command["generation"]) is not int):
            raise ValueError("invalid FairWait owner-drain command")
    count = len(plan["drains"])
    if (len({c["host"] for c in plan["drains"]}) != count or len({c["id"] for c in plan["drains"]}) != count
            or plan["generation"] < count
            or sorted(c["generation"] for c in plan["drains"]) != list(range(plan["generation"] - count, plan["generation"]))):
        raise ValueError("owner drains must exactly account for the held generation")


def _verify_credit_file(path, plan):
    if path != BRIX2_LEDGER:
        raise RuntimeError("unexpected Brix2 FairWait ledger path")
    entry = path.lstat()
    if not stat.S_ISREG(entry.st_mode) or (entry.st_dev, entry.st_ino) != (plan["device"], plan["inode"]):
        raise RuntimeError("FairWait ledger identity differs from the manifest")


def _credit_snapshot(db, current):
    return {"schema": _credit_schema(db),
            "waits": db.execute("SELECT * FROM fleet_fair_wait ORDER BY policy,attempt").fetchall(),
            "hosts": db.execute("SELECT * FROM fleet_fair_host ORDER BY host").fetchall(),
            "scans": db.execute("SELECT * FROM fleet_fair_scan ORDER BY policy").fetchall() if current else []}


def migrate_credit(control, client, plan):
    """Transition only FairWait accounting at an operator-owned, same-binding fence."""
    _credit_manifest(plan)
    ledger = control.ledger
    forward = plan["direction"] == "upgrade"
    requested = json.dumps(plan, sort_keys=True)
    generation = plan["generation"]
    if plan["binding"] != control.binding or not control.fair_policies:
        raise RuntimeError("FairWait configuration differs from the pinned binding")
    _verify_credit_file(ledger.path, plan)
    with control.tick_lock(), ledger.exclusive_execution(wait=False), closing(ledger._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_credit_file(ledger.path, plan)
        control.load(db)
        db.execute(CREDIT_AUDIT)
        # Check the audit table and all its dependents before trusting a replay
        # result or performing writes to any application table.
        current = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_fair_scan'").fetchone()
        _require_schema(db, bool(current))
        receipt = db.execute("SELECT manifest,generation FROM fleet_fair_credit_migrations WHERE id=?",
                             (plan["id"],)).fetchone()
        if receipt:
            if receipt != (requested, generation + 1):
                raise RuntimeError("FairWait schema transaction ID conflicts with its committed receipt")
            if control.generation != receipt[1]:
                raise RuntimeError("schema transaction is historical; inspect its audit before recovery")
            _require_schema(db, forward)
            return {"status": "already_committed", "id": plan["id"], "generation": receipt[1]}
        if control.generation != generation or control.preference is not None:
            raise RuntimeError("FairWait held generation or preference changed")
        if not forward:
            prior = db.execute("SELECT id,manifest,generation FROM fleet_fair_credit_migrations "
                               "ORDER BY generation DESC LIMIT 1").fetchone()
            original = json.loads(prior[1]) if prior else {}
            if (not prior or prior[0] != plan["reverses"] or prior[2] >= generation
                    or original.get("direction") != "upgrade"
                    or any(original.get(field) != plan[field] for field in ("binding", "device", "inode", "poller"))):
                raise RuntimeError("inverse does not match the last audited upgrade of this ledger")
        _require_schema(db, not forward)
        owners = {host for host, flags in control.flags.items() if flags["enrolled"]}
        if owners != {c["host"] for c in plan["drains"]} or any(not control.flags[h]["drain"] for h in owners):
            raise RuntimeError("FairWait requires exact owned holds on all enrolled owners")
        for command in plan["drains"]:
            row = db.execute("SELECT command,result FROM fleet_scheduler_results WHERE id=?", (command["id"],)).fetchone()
            result = json.loads(row[1]) if row else {}
            if (not row or json.loads(row[0]) != command or result.get("id") != command["id"]
                    or result.get("status") != "acknowledged"):
                raise RuntimeError("missing exact acknowledged owner drain")
        if (db.execute("SELECT 1 FROM vm_leases WHERE phase!='released' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM fleet_scheduler_admission LIMIT 1").fetchone()):
            raise RuntimeError("FairWait schema migration requires zero leases and admission intents")
        require_fenced_poller(plan["poller"])
        remote = client.collector_generation(require_controller=True)
        if type(remote) is not int or remote != generation:
            raise RuntimeError("collector did not confirm the exact held generation")
        before = _credit_snapshot(db, not forward)
        if forward:
            vm_fairness.upgrade_wait_credit(db)
        else:
            # A legacy row is itself live authority. It cannot represent an
            # interrupted wait without counting the unobserved fence interval.
            db.execute("DROP TABLE fleet_fair_wait")
            db.execute(vm_fairness.LEGACY_WAIT_TABLE)
            db.execute("DROP TABLE fleet_fair_scan")
        vm_fairness.revoke(db)
        _require_schema(db, forward)
        after = _credit_snapshot(db, forward)
        db.execute("INSERT INTO fleet_fair_credit_migrations VALUES (?,?,?,?,?,?)",
                   (plan["id"], generation + 1, requested, json.dumps(before), json.dumps(after), int(time())))
        observations = control.observe()
        require_fenced_poller(plan["poller"])
        _verify_credit_file(ledger.path, plan)
        if any(not control.verified(h, observations) or control.workers[h].empty_verified is not True for h in owners):
            raise RuntimeError("every enrolled owner must freshly verify its empty slot")
        if db.execute("UPDATE fleet_scheduler SET generation=? WHERE singleton=1 AND binding=? AND generation=?",
                      (generation + 1, control.binding, generation)).rowcount != 1:
            raise RuntimeError("FairWait schema generation changed during migration")
        return {"status": "committed", "id": plan["id"], "generation": generation + 1}
