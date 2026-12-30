"""Pure M1.2 incident derivation from one immutable, dated batch.

No controls are issued here. Legacy agent capacity/intent is supporting
context, not trustworthy admission evidence. Saturation remains unknown when
such evidence is unavailable; the current producer intentionally supplies none.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

from .operations import IncidentObservation, incident_fingerprint, json_text, thaw

KINDS = frozenset({"selector_unsatisfiable", "pool_offline", "pickup_unobserved",
                   "pool_saturated", "agent_silent", "capacity_single_host", "unclaimed_activity"})
SELECTOR_KINDS = KINDS - {"agent_silent", "unclaimed_activity"}  # derived per (repo, labels) selector


@dataclass(frozen=True)
class DetectorConfig:
    version: str = "1"
    confirmation_seconds: int = 5
    saturation_seconds: int = 300
    agent_stale_seconds: int = 60
    critical_selectors: tuple = ()
    # Unattributed host activity becomes an incident once it has lasted this long, or at once
    # when a CI job on that host is waiting or slowed (cifleet/activity_match.py).
    unclaimed_grace_seconds: int = 600
    # The Firecracker controller stops placing on a worker once every host agent of its host has been
    # silent this long, and resumes once they report again (cifleet/claims_api.py agent_cordons).
    agent_cordon_seconds: int = 300

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) - {"detector_version", "confirmation_seconds",
                "saturation_seconds", "agent_stale_seconds", "critical_selectors", "unclaimed_grace_seconds",
                "agent_cordon_seconds"}:
            raise ValueError("invalid operations detector configuration")
        version = value.get("detector_version", "1")
        if not isinstance(version, str) or not 1 <= len(version) <= 64:
            raise ValueError("invalid detector version")
        times = [value.get(k, default) for k, default in (("confirmation_seconds", 5),
                 ("saturation_seconds", 300), ("agent_stale_seconds", 60), ("unclaimed_grace_seconds", 600),
                 ("agent_cordon_seconds", 300))]
        if any(type(t) is not int or not 1 <= t <= 86400 for t in times):
            raise ValueError("invalid detector threshold")
        if "agent_cordon_seconds" not in value:
            times[4] = max(times[4], times[2])  # the default never undercuts a longer stale threshold
        elif times[4] < times[2]:
            raise ValueError("agent_cordon_seconds must be at least agent_stale_seconds")
        entries = value.get("critical_selectors", [])
        if not isinstance(entries, list) or len(entries) > 128:
            raise ValueError("invalid critical selectors")
        critical = []
        for item in entries:
            if not isinstance(item, dict) or set(item) != {"repo", "labels"}:
                raise ValueError("critical selector requires repo and labels")
            repo, labels = item["repo"], item["labels"]
            if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                raise ValueError("invalid critical selector repository")
            if not isinstance(labels, list) or not labels or len(labels) > 32 or any(
                    not isinstance(x, str) or not 1 <= len(x) <= 128 for x in labels):
                raise ValueError("invalid critical selector labels")
            critical.append((repo, tuple(sorted(set(labels)))))
        return cls(version, *times[:3], tuple(sorted(set(critical))), times[3], times[4])


def _fresh(e, key, repo=None):
    source = e.source_versions.get(key, {})
    detail = source.get("coverage", {})
    scoped = detail.get("scope") != "repo" or detail.get("scope_repo") == repo
    return source.get("quality") == "fresh" and detail.get("complete", True) and scoped


def _impact(jobs, ready_since):
    unique = {(j.get("repo"), j.get("run_id"), j.get("job_id")): j for j in jobs}
    ordered = sorted(unique, key=lambda key: tuple(str(x) for x in key))
    prs = sorted({(j.get("repo"), str(j["pr"])) for j in unique.values() if j.get("pr")})
    return {"ready_jobs": len(unique), "jobs": [list(k) for k in ordered[:50]],
            "prs": [list(k) for k in prs[:50]], "pr_count": len(prs),
            "truncated": len(unique) > 50 or len(prs) > 50, "total_known": True,
            "criticality": "unknown",
            # Stable first-ready instants, never elapsed clocks in the hash.
            "ready_since": {str(k[2]): ready_since.get(str(k[2])) for k in ordered[:50]}}


ACTIVITY_LINGER_SECONDS = 120  # cifleet/activity_match.LINGER_SECONDS: absent this long, an item has ended


def _agent_reporting(e, agent):
    """The agent's last report arrived within its TTL and succeeded (operations.SourceTracker)."""
    source = e.source_versions.get(f"agent:{agent}", {})
    return source.get("communication_fresh") is True and source.get("status") == "ok"


def _unclaimed_activity(e, facts, old, config, emit, retired_agents=()):
    """Activity no CI job and no claim accounts for, past its grace or competing with a waiting or slowed job.

    It clears only when the item has been absent for ACTIVITY_LINGER_SECONDS (it ended, a claim now
    covers it, or it stayed under the agent's thresholds that long, which activity_match also counts as
    ended) and, for at least that long without a break, its host was observed with no gap that could
    hide its kind, by an agent that is reporting (the collector's visible_since per host and kind). So a
    cut scan, a short dip, a scan the Docker API or session records were missing from, and the first
    reports after an agent or collector outage do not clear it. "Reporting" is the agent source's
    communication freshness, as agent_silent uses: agent receipts never carry collector ordering, so
    their quality is never "fresh"; the unbroken observed linger is what rules out a stale report.
    While the ledger cannot be read nothing new opens, since claimed work would look unclaimed; open
    ones are left unknown."""
    scope = {"forge": facts.get("forge_identity", "unknown")}
    coverage = facts.get("activity_coverage") or {}
    ledger = facts.get("activity_ledger") == "available"
    current = {}
    for item in facts.get("unclaimed_activity", ()) if ledger else ():
        subject = hashlib.sha256(item["key"].encode()).hexdigest()
        current[subject] = item
        persisted = e.received_at - item["unattributed_since"] >= config.unclaimed_grace_seconds
        prior = old.get(incident_fingerprint("unclaimed_activity", scope, subject))
        if not (persisted or item["contended"] or prior):
            continue
        resource = {"subject": subject, "host": item["host"], "agent": item.get("agent"), "key": item["key"][:200],
                    "kind": item.get("kind"), "name": item.get("name")}
        emit(IncidentObservation("unclaimed_activity", scope, subject, resource, "present", severity="warn",
            detector_version=config.version,
            evidence={"user": item.get("user"), "source": item.get("source"), "access": item.get("access"),
                      "unattributed_since": item["unattributed_since"],
                      "opened_by": "contended" if item["contended"] and not persisted else "grace_elapsed"}))
    for prior in old.values():
        if prior["kind"] != "unclaimed_activity" or prior["resource"]["subject"] in current:
            continue
        resource = prior["resource"]
        if resource.get("agent") in retired_agents:
            emit(IncidentObservation("unclaimed_activity", prior["scope"], resource["subject"], resource, "retired",
                severity=prior["severity"], detector_version=prior["detector_version"],
                clear_reason="host_decommissioned"))
            continue
        host = coverage.get(resource.get("host")) or {}
        if host.get("state") == "excluded":  # the operator took the host out of detection
            emit(IncidentObservation("unclaimed_activity", prior["scope"], resource["subject"], resource, "retired",
                severity=prior["severity"], detector_version=prior["detector_version"],
                clear_reason="host_excluded"))
            continue
        gone = (prior.get("last_confirmed_at") is not None
                and e.received_at - prior["last_confirmed_at"] >= ACTIVITY_LINGER_SECONDS)
        since = (host.get("visible_since") or {}).get(resource.get("kind"))
        watched = type(since) is int and e.received_at - since >= ACTIVITY_LINGER_SECONDS
        if (ledger and gone and watched and host.get("state") == "observed" and not host.get("truncated")
                and resource.get("agent") and _agent_reporting(e, resource["agent"])):
            emit(IncidentObservation("unclaimed_activity", prior["scope"], resource["subject"], resource, "absent",
                severity=prior["severity"], detector_version=config.version,
                clear_reason="activity_ended_or_claimed"))
        # Otherwise it is left unknown (below): open, but not confirmed, until the linger has passed.


def derive_observations(e, previous, config, candidates=None, *, max_open=1000, retired_agents=()):
    """Return observations and next candidates; caller installs candidates on commit.

    previous contains ALL open episodes (bounded by the storage admission cap),
    not the paginated console preview. Configuration retirement is emitted on
    one tick; reopening the same fingerprint may occur on a subsequent tick.
    """
    fresh_cache = {}
    def fresh(key, repo=None):
        cache_key = (key, repo)
        if cache_key not in fresh_cache:
            fresh_cache[cache_key] = _fresh(e, key, repo)
        return fresh_cache[cache_key]
    facts = e.fleet_snapshot
    snapshot = facts.get("classified", {})
    watched = set(e.coverage.get("watched_repos", ()))
    registry = snapshot.get("runners", ())
    raw_waiting = list(snapshot.get("jobs", {}).get("waiting", ()))
    def exclusion_known(job):
        flags = set(job.get("flags", ())) & {"superseded", "dead_on_pickup"}
        if not flags:
            return False
        if not fresh(f"forge:jobs:{job['run_id']}") or not fresh(f"forge:workflows:{job.get('repo')}"):
            return False
        # Supersession requires a complete newer-run view; current producer's
        # one-page runs listing cannot establish it for exclusion purposes.
        return "superseded" not in flags or fresh(f"forge:runs:{job.get('repo')}")
    waiting = [j for j in raw_waiting if not exclusion_known(j)]
    selected_groups = {(s["repo"], tuple(sorted(set(s["labels"])))) for s in facts.get("selectors", ())}
    groups = set(selected_groups)
    jobs_by_selector = {}
    for job in waiting:
        if job.get("repo"):
            key = (job["repo"], tuple(sorted(set(job.get("runs_on", ())))))
            jobs_by_selector.setdefault(key, []).append(job)
    groups.update(jobs_by_selector)
    runner_labels = [(r, set(r.get("labels", ()))) for r in registry]
    groups.update(config.critical_selectors)
    old = {i["fingerprint"]: i for i in previous if i["kind"] in KINDS}
    for i in old.values():
        if i["kind"] in SELECTOR_KINDS:
            groups.add((i["scope"].get("repo"), tuple(i["resource"].get("labels", ()))))
    out, pending = {}, {}
    before = candidates or {}
    ready_since = facts.get("ready_since", {})

    def emit(o, *, delay=False, versions=()):
        prior = old.get(o.fingerprint)
        if not prior and o.condition != "present":
            return
        if prior and prior["detector_version"] != config.version:
            o = IncidentObservation(o.kind, o.scope, o.subject, o.resource, "retired",
                detector_version=prior["detector_version"], clear_reason="detector_version_changed")
        elif delay and o.condition == "present" and o.quality == "fresh" and not prior:
            first = before.get(o.fingerprint)
            if not first or first["generation"] != e.collector_generation:
                first = {"at": e.received_at, "versions": tuple(versions), "generation": e.collector_generation}
            confirmed = (all(a is not None and a != b for a, b in zip(versions, first["versions"]))
                         and e.received_at - first["at"] >= config.confirmation_seconds)
            if not confirmed:
                if len(pending) < 1000:
                    pending[o.fingerprint] = first
                return
        out[o.fingerprint] = o

    for repo, labels in sorted(groups, key=lambda item: str(item)):
        if not repo or not labels:
            continue
        scope = {"forge": facts.get("forge_identity", "unknown"), "repo": repo}
        subject = hashlib.sha256(json_text(list(labels)).encode()).hexdigest()
        resource = {"subject": subject, "labels": list(labels), "repo": repo}
        requested_labels = set(labels)
        matches = [r for r, carried in runner_labels if requested_labels <= carried and
                   (r.get("scope") != "repo" or r.get("scope_repo") == repo)]
        jobs = jobs_by_selector.get((repo, labels), [])
        jobs_known = all(fresh(f"forge:jobs:{j['run_id']}") and
                         not (set(j.get("flags", ())) & {"superseded", "dead_on_pickup"}) for j in jobs)
        registrations = fresh("forge:runners", repo) and e.coverage.get("fleet_batch_applied", False)
        queue = fresh("forge:queue", repo) and e.coverage.get("fleet_batch_applied", False)
        definition = fresh(f"forge:workflows:{repo}")
        selected = (repo, labels) in selected_groups
        retired_scope = (repo not in watched and fresh("forge:repositories"))
        removed = definition and queue and not selected and not jobs and (repo, labels) not in config.critical_selectors
        impact = _impact(jobs, ready_since)
        versions = tuple(e.source_versions.get(k, {}).get("source_version") for k in ("forge:runners", "forge:queue"))
        for kind in sorted(SELECTOR_KINDS):
            if kind == "capacity_single_host" and (repo, labels) not in config.critical_selectors:
                relevant = True  # Existing critical policy scope may need retirement.
                policy_removed = True
            else:
                relevant, policy_removed = True, False
            if not relevant:
                continue
            prior = old.get(incident_fingerprint(kind, scope, subject))
            if policy_removed and not prior:
                continue
            if retired_scope or removed or policy_removed:
                emit(IncidentObservation(kind, scope, subject, resource, "retired", detector_version=config.version,
                    clear_reason="watch_scope_removed" if retired_scope else "selector_policy_removed"))
                continue
            evidence = {"labels": list(labels), "eligible": sorted(r.get("uuid") or str(r["id"]) for r in matches),
                        "qualification": "not_established"}
            condition, quality, reason = "unknown", "unknown", None
            if kind == "selector_unsatisfiable" and registrations and (definition or jobs_known and jobs or prior and matches):
                pools = [pool for pool in snapshot.get("pools", ()) if tuple(pool["labels"]) == labels]
                on_demand = queue and jobs and all(job.get("class") == "on_demand" for job in jobs) and any(
                    repo in pool.get("on_demand_repos", ()) for pool in pools)
                awaiting = (queue and any(job.get("awaiting_scheduler") is True
                                          or job.get("stale_scheduler_eligibility") is True for job in jobs)
                            and all(job.get("class") == "on_demand" or job.get("awaiting_scheduler") is True
                                    or job.get("stale_scheduler_eligibility") is True for job in jobs)
                            and any(repo in pool.get("awaiting_scheduler_repos", ()) for pool in pools))
                if awaiting and not matches:
                    evidence["scheduler_observation"] = "pending"
                else:
                    # A scaler pool (the roster's `scaler_pools`) has no registration until a job asks. It is
                    # a fault only while a job waits that the scaler will not serve (class unsatisfiable).
                    scaler = (not matches and any(pool.get("scaler") is True for pool in pools)
                              and all(job.get("class") == "on_demand" for job in jobs))
                    condition, quality = ("absent" if matches or on_demand or scaler else "present"), "fresh"
                    reason = ("on_demand_provisioner_observed" if on_demand else
                              "scaler_pool_observed" if scaler else "matching_registration_observed")
            elif kind == "capacity_single_host" and registrations:
                bindings = facts.get("host_bindings", {})
                hosts = {bindings.get(r.get("uuid")) for r in matches}
                if matches and None not in hosts:
                    evidence["physical_hosts"] = sorted(hosts)
                    condition, quality = ("present" if len(hosts) == 1 else "absent"), "fresh"
                    reason = "independent_host_coverage_changed"
            elif kind in ("pool_offline", "pickup_unobserved", "pool_saturated") and registrations and queue and jobs_known:
                if not jobs:
                    condition, quality, reason = "absent", "fresh", "no_current_demand"
                elif kind == "pool_offline" and matches and all(not r.get("online") for r in matches):
                    if not any(r.get("paused") or r.get("expected_offline") or r.get("waiting_turn")
                               for r in matches):
                        condition, quality = "present", "fresh"
                        evidence["operator_intent"] = "unverified"
                elif kind == "pickup_unobserved" and any(j.get("class") == "not_picked_up" for j in jobs):
                    condition, quality = "present", "fresh"
                    evidence["cause"] = "unverified"
                elif kind == "pickup_unobserved" and prior and (not matches or all(not r.get("online") for r in matches)):
                    condition, quality, reason = "absent", "fresh", "different_registration_blocker_observed"
                elif kind == "pool_saturated":
                    proof = facts.get("capacity_proof", {})
                    # No legacy/default capacity can enter this branch.
                    known = matches and all(r.get("online") and not r.get("paused") and
                        proof.get(r.get("uuid"), {}).get("quality") == "fresh" and
                        proof[r["uuid"]].get("paused") is False and
                        type(proof[r["uuid"]].get("slots")) is int and proof[r["uuid"]]["slots"] > 0 and
                        type(proof[r["uuid"]].get("busy")) is int and proof[r["uuid"]]["busy"] >= 0 for r in matches)
                    if known:
                        saturated = all(proof[r["uuid"]].get("busy", 0) >= proof[r["uuid"]]["slots"] for r in matches)
                        waited = any(ready_since.get(str(j["job_id"])) is not None and
                                     e.received_at - ready_since[str(j["job_id"])] >= config.saturation_seconds for j in jobs)
                        if saturated and waited:
                            condition, quality = "present", "fresh"
                        elif not saturated:
                            condition, quality, reason = "absent", "fresh", "fresh_capacity_observed"
                        # A young lower bound cannot prove an old wait ended.
                if prior and condition == "unknown" and kind != "pool_saturated":
                    # A genuinely NEW eligible pickup is stronger than online or
                    # default-unpaused display state; old running work proves nothing.
                    for j in snapshot.get("jobs", {}).get("running", ()):
                        if (j.get("repo") == repo and tuple(sorted(set(j.get("runs_on", ())))) == labels
                                and j.get("started_exact") is True
                                and j.get("runner") in {r.get("name") for r in matches}
                                and j.get("started") is not None and j["started"] > prior["last_confirmed_at"]
                                and fresh(f"forge:jobs:{j['run_id']}")):
                            condition, quality, reason = "absent", "fresh", "eligible_pickup_observed"
                            runner = next(r for r in matches if r.get("name") == j["runner"])
                            keys = ("forge:runners", "forge:queue", f"forge:jobs:{j['run_id']}")
                            evidence["postcondition"] = {"kind": reason, "runner_uuid": runner.get("uuid"),
                                "task_id": j.get("task_id"), "started_at": j["started"], "observed_at": e.received_at,
                                "collector_generation": e.collector_generation,
                                "sources": {k: e.source_versions[k]["source_version"] for k in keys}}
                            break
            if condition == "unknown" and not prior:
                continue
            if not prior and condition != "present":
                continue  # No episode can be updated; avoid validating discarded storage input.
            emit(IncidentObservation(kind, scope, subject, resource, condition, quality=quality,
                severity="info" if kind == "capacity_single_host" else "blocking" if kind == "selector_unsatisfiable" else "warn",
                detector_version=config.version, evidence=evidence, impact=impact,
                clear_reason=reason if condition == "absent" else None),
                delay=kind in ("pool_offline", "pickup_unobserved"), versions=versions)

    for key, source in e.source_versions.items():
        if not key.startswith("agent:") or source.get("coverage", {}).get("role") != "host":
            continue
        agent = key.removeprefix("agent:")
        if agent in retired_agents:
            continue
        received = source.get("received_at")
        if received is None:
            continue
        silent = e.received_at - received > config.agent_stale_seconds
        current = source.get("communication_fresh", False)
        condition = "present" if silent else "absent" if current else "unknown"
        scope = {"forge": facts.get("forge_identity", "unknown")}
        resource = {"subject": agent, "agent": agent}
        emit(IncidentObservation("agent_silent", scope, agent, resource, condition,
            quality="unknown" if condition == "unknown" else "fresh", detector_version=config.version,
            evidence={"last_received_at": received, "meaning": "communication_only"},
            clear_reason="communication_restored" if condition == "absent" else None))
    _unclaimed_activity(e, facts, old, config, emit, retired_agents)
    # Missing sources or invalid data do not leave unseen active subjects fresh.
    for fingerprint, incident in old.items():
        if fingerprint in out:
            continue
        subject = incident["resource"]["subject"]
        if incident["kind"] == "agent_silent" and subject in retired_agents:
            out[fingerprint] = IncidentObservation(
                incident["kind"], incident["scope"], subject, incident["resource"], "retired",
                severity=incident["severity"], detector_version=incident["detector_version"],
                evidence=json.loads(incident["evidence_json"]), clear_reason="host_decommissioned")
        else:
            emit(IncidentObservation(incident["kind"], incident["scope"], subject, incident["resource"],
                "unknown", quality="unknown", detector_version=config.version))
    existing = [o for key, o in out.items() if key in old]
    positive = [o for key, o in sorted(out.items()) if key not in old and o.condition == "present"]
    slots = max(0, max_open - len(previous))
    diagnostics = {"new_incidents_omitted": max(0, len(positive) - slots)}
    return existing + positive[:slots], pending, diagnostics
