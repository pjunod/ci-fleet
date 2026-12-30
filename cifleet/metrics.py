"""Prometheus exposition for a snapshot.

Labels are pool, host, runner, class and severity only — never a PR, run or
task — so cardinality is bounded by the size of the fleet. The lane adds
bounded state/kind/reason labels and, for wasted seats, the 20 worst sessions.
"""

from __future__ import annotations


def _escape(value) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render(snapshot: dict, *, poll_seconds: float, api_calls: int, forge_up: bool, operations: dict | None = None,
           lane: dict | None = None, failures: dict | None = None) -> str:
    lines: list[str] = []

    def family(name: str, kind: str, help_text: str, samples):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            if value is None:
                continue
            rendered = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
            lines.append(f"{name}{{{rendered}}} {value}" if rendered else f"{name} {value}")

    counts = snapshot["counts"]
    family("ci_fleet_forgejo_up", "gauge", "1 when the last poll of the forge succeeded.", [({}, int(forge_up))])
    family("ci_fleet_poll_duration_seconds", "gauge", "Wall time of the last poll.", [({}, round(poll_seconds, 3))])
    family("ci_fleet_forgejo_api_calls_total", "counter", "Forge API calls made by the collector.", [({}, api_calls)])
    family("ci_fleet_jobs", "gauge", "Jobs by state.",
           [({"state": state}, counts[state]) for state in ("running", "waiting", "blocked")])
    family("ci_fleet_waiting_jobs", "gauge", "Waiting and blocked jobs by why-waiting class.",
           [({"class": name}, value) for name, value in snapshot["classes"].items()])
    family("ci_fleet_unsatisfiable_jobs", "gauge", "Jobs without a matching registration or observed provisioner.",
           [({}, counts["unsatisfiable"])])
    family("ci_fleet_unsatisfiable_pools", "gauge", "Requested pools without a registered runner or observed provisioner.",
           [({}, sum(pool.get("unsatisfiable", pool["requested"] and not pool["registered"])
                     for pool in snapshot["pools"]))])
    family("ci_fleet_oldest_wait_seconds", "gauge", "Oldest waiting job's wait.", [({}, snapshot["oldest_wait"])])
    requested = [pool for pool in snapshot["pools"] if pool["requested"] or pool["waiting"]]
    family("ci_fleet_pool_runners", "gauge", "Runners per requested pool by state.",
           [({"pool": pool["name"], "state": state}, pool[state])
            for pool in requested for state in ("registered", "online", "busy", "free", "waiting")])
    family("ci_fleet_pool_oldest_wait_seconds", "gauge", "Oldest wait per requested pool.",
           [({"pool": pool["name"]}, pool["oldest_wait"]) for pool in requested])
    family("ci_fleet_pool_next_schedule_timestamp", "gauge", "Next scheduled run that requests the pool.",
           [({"pool": pool["name"]}, pool["next_schedule"]) for pool in requested if pool["next_schedule"]])
    family("ci_fleet_runner_up", "gauge", "1 when the runner is online.",
           [({"runner": r["name"], "host": r["alias"]}, int(r["online"])) for r in snapshot["runners"]])
    family("ci_fleet_runner_busy", "gauge", "Jobs the runner is executing.",
           [({"runner": r["name"], "host": r["alias"]}, r["busy"]) for r in snapshot["runners"]])
    family("ci_fleet_runner_paused", "gauge", "1 when the runner is drained or paused.",
           [({"runner": r["name"], "host": r["alias"]}, int(r["paused"])) for r in snapshot["runners"]])
    severities: dict[str, int] = {}
    for finding in snapshot["drift"]:
        severities[finding["severity"]] = severities.get(finding["severity"], 0) + 1
    family("ci_fleet_drift_findings", "gauge", "Roster-vs-live drift findings by severity.",
           [({"severity": severity}, severities.get(severity, 0)) for severity in ("blocking", "warn", "info")])
    view = snapshot.get("activity") or {"hosts": [], "unattributed": [], "attributed": []}
    unclaimed: dict[tuple[str, str], int] = {}
    for entry in view["unattributed"]:
        unclaimed[(entry["host"], entry["kind"])] = unclaimed.get((entry["host"], entry["kind"]), 0) + 1
    family("ci_fleet_unclaimed_activity", "gauge",
           "Logins and process groups on a host that match no CI job and no claim, by kind.",
           [({"host": host, "kind": kind}, count) for (host, kind), count in sorted(unclaimed.items())])
    family("ci_fleet_activity_observed", "gauge",
           "1 when the host's agent currently observes activity; 0 means no unclaimed activity is not proof of none.",
           [({"host": row["host"], "coverage": row["coverage"]}, int(row["coverage"] == "observed"))
            for row in view["hosts"]])
    host_cpu, host_mem, ages = [], [], []
    for host in snapshot["hosts"]:
        metrics = host.get("metrics") or {}
        for owner, cores in (metrics.get("cpu_used") or {}).items():
            host_cpu.append(({"host": host["alias"], "owner": owner}, round(cores, 3)))
        for owner, used in (metrics.get("mem_used") or {}).items():
            host_mem.append(({"host": host["alias"], "owner": owner}, int(used)))

    family("ci_fleet_host_cpu_cores", "gauge", "Cores in use per host by owner (ci, plurx, other).", host_cpu)
    family("ci_fleet_host_memory_bytes", "gauge", "Memory in use per host by owner.", host_mem)
    for agent, info in sorted((snapshot.get("agents") or {}).items()):
        ages.append(({"agent": agent, "host": info.get("host") or ""}, info.get("age")))
    family("ci_fleet_agent_age_seconds", "gauge",
           "Seconds since each agent last reported; kept for every agent ever seen, so silence grows it.", ages)
    if operations is not None:
        available = bool(operations.get("available"))
        family("ci_fleet_operations_up", "gauge", "1 when operations storage/component is available.", [({}, int(available))])
        if available:
            family("ci_fleet_operations_detectors_up", "gauge", "1 when detector configuration/admission is not degraded.",
                   [({}, int(not operations.get("detector_error")))])
            family("ci_fleet_operations_coverage_complete", "gauge", "1 when committed source and detector coverage is complete.",
                   [({}, int(bool(operations.get("coverage", {}).get("complete")) and not operations.get("detector_error")))])
            family("ci_fleet_operations_observation_stale", "gauge", "1 when committed observation is stale or absent.",
                   [({}, int(operations["observation_stale"]))])
            family("ci_fleet_operations_pending_journal_events", "gauge", "Facts awaiting journal publication.",
                   [({}, operations["pending_journal_events"])])
            family("ci_fleet_operations_storage_bytes", "gauge", "Operations logical payload bytes, excluding SQLite overhead.",
                   [({}, operations["storage"]["logical_bytes"])])
            family("ci_fleet_operations_incidents", "gauge", "Retained open incidents by bounded kind, severity and quality.",
                   [({k: r[k] for k in ("kind", "severity", "quality")}, r["count"])
                    for r in operations["aggregates"]["incidents"]])
            family("ci_fleet_operations_actions", "gauge", "Retained actions by bounded state and protection; not lifetime totals.",
                   [({k: r[k] for k in ("state", "protection")}, r["count"])
                    for r in operations["aggregates"]["actions"]])
            family("ci_fleet_operations_omitted_incidents", "gauge", "New incident admissions omitted in the committed batch.",
                   [({}, operations.get("coverage", {}).get("detector_diagnostics", {}).get("new_incidents_omitted", 0))])
    if lane is not None:
        _lane(family, lane)
    if failures is not None:
        family("ci_fleet_job_failures", "gauge", "Failed jobs in the last 24 hours by cause and side (runner, change, echo, unknown).",
               [({"cause": entry["cause"], "side": entry["side"]}, entry["count"]) for entry in failures["causes"]])
        family("ci_fleet_job_failures_unread", "gauge", "Failed jobs in the last 24 hours whose log is not classified yet.",
               [({}, failures["pending"])])
    return "\n".join(lines) + "\n"


def _lane(family, lane: dict) -> None:
    """The requested lane and its shadow batching controller (cifleet/lane.py)."""
    kpis, inputs = lane["kpis"], lane.get("inputs") or {}
    family("ci_fleet_lane_runs_per_merged_pr", "gauge",
           "Heavy lane runs (requested or not) per PR that passed, over 7 days; about 4.3 before the requested lane.",
           [({}, kpis.get("runs_per_merged_pr"))])
    family("ci_fleet_lane_runs", "gauge", "Heavy lane runs retained (60 days) by conclusion and whether ci-fleet requested them.",
           [({"conclusion": c, "requested": r}, n) for (c, r), n in sorted(lane["runs"].items())])
    family("ci_fleet_lane_up", "gauge", "1 when the last lane observation succeeded.", [({}, int(not lane.get("error")))])
    family("ci_fleet_lane_events_retained", "gauge", "Lane journal events by kind in the retained 30-day window.",
           [({"kind": kind}, n) for kind, n in sorted(lane["events"].items())])
    attempts = lane.get("attempts") or []
    family("ci_fleet_lane_attempts_per_pr", "gauge", "Mean and maximum lane requests per PR over 7 days.",
           [({"stat": "mean"}, round(sum(attempts) / len(attempts), 3) if attempts else None),
            ({"stat": "max"}, max(attempts) if attempts else None)])
    family("ci_fleet_lane_verdict_p90_seconds", "gauge", "p90 request-to-verdict over 7 days.", [({}, kpis.get("verdict_p90"))])
    family("ci_fleet_lane_seats_wasted", "gauge", "Requests that went stale, were left or closed, 7 days (per session: console).",
           [({"state": s}, lane["wasted"].get(s, 0)) for s in ("stale", "left", "closed")])
    family("ci_fleet_batch_mode", "gauge", "1 for the selected batching mode.",
           [({"mode": m}, int(lane["mode"] == m)) for m in ("off", "auto", "on")])
    family("ci_fleet_batch_paused", "gauge", "1 while new batches are paused.", [({}, int(bool(lane.get("paused"))))])
    family("ci_fleet_batch_state", "gauge", "1 for the controller's current state (shadow while batching is not built).",
           [({"state": s}, int(lane["state"] == s)) for s in ("idle", "engaged", "tripped", "stale")])
    family("ci_fleet_batch_size", "gauge", "The batch size the measured failure rate allows now.", [({}, lane["size"])])
    family("ci_fleet_batch_transitions_retained", "gauge", "Controller transitions by kind in the retained 60-day window.",
           [({"kind": k}, n) for k, n in sorted(lane["transitions"].items())])
    family("ci_fleet_batch_demand", "gauge", "Lane requests in the last hour.", [({}, inputs.get("demand"))])
    family("ci_fleet_batch_queue_wait_seconds", "gauge", "Predicted wait for a heavy lane slot.", [({}, inputs.get("queue_wait"))])
    family("ci_fleet_batch_lane_p50_seconds", "gauge", "Median requested-run wall time, 7 days.", [({}, inputs.get("lane_p50"))])
    family("ci_fleet_batch_pr_failure_ratio", "gauge", "p-hat: failed share of recent finished requests.", [({}, inputs.get("p_hat"))])
    family("ci_fleet_batch_flake_ratio", "gauge", "Passes that followed a failure of the same head, as a share of passes.",
           [({}, inputs.get("flake_rate"))])
    family("ci_fleet_batch_input_age_seconds", "gauge", "Age of the snapshot the controller read.", [({}, inputs.get("input_age"))])
    family("ci_fleet_batch_shadow_runs_per_verdict", "gauge", "Shadow batches: runs per verdict they would have spent (24 h).",
           [({}, kpis.get("shadow_runs_per_verdict"))])
    family("ci_fleet_batch_shadow_saved_runs", "gauge", "Shadow batches: runs saved against solo (24 h).",
           [({}, kpis.get("shadow_saved"))])
    batches = lane.get("batches") or {}
    family("ci_fleet_batch_batches_in_flight", "gauge", "Batch nodes pending or running (0 when batches are not configured).",
           [({}, batches.get("in_flight", 0))])
    family("ci_fleet_batch_nodes_total", "gauge", "Batch nodes by state over 24 h: green, red, eliminated, dissolved, empty.",
           [({"state": state}, batches.get(state, 0)) for state in ("green", "red", "eliminated", "dissolved", "empty")])
