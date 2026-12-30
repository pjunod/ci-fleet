"""One why-waiting vocabulary for incidents, drift findings and fleet alerts.

The jobs classifier (cifleet.fleet.classify) already says why a job waits:
unsatisfiable, offline_only, busy, not_picked_up, on_demand, queued, held,
blocked. Incidents, drift findings and the Runners alerts describe the same
causes from the pool's side; ``why_class`` names each of them with the job
class it explains, so every client words them alike without its own mapping
table. Three causes are not about a waiting job and keep their own key:
agent_silent, content_changed and single_host_pool. Anything else (unclaimed
activity, label hygiene, lane health) has no why-waiting class: ``None``.
"""
from __future__ import annotations

JOB_CLASSES = ("unsatisfiable", "offline_only", "busy", "not_picked_up", "on_demand", "queued", "held", "blocked")
OTHER_CLASSES = ("agent_silent", "content_changed", "single_host_pool")
CLASSES = JOB_CLASSES + OTHER_CLASSES

# Operations incident kinds (cifleet/operations_detectors.py, recovery.py, scheduler_plane.py).
INCIDENT = {
    "selector_unsatisfiable": "unsatisfiable",
    "pool_offline": "offline_only",
    "pool_saturated": "busy",
    "pickup_unobserved": "not_picked_up",
    "recovery_pickup_missing": "not_picked_up",
    "agent_silent": "agent_silent",
    "scheduler_content_untrusted": "content_changed",
    "capacity_single_host": "single_host_pool",
}

# Drift findings and Runners alerts (cifleet/fleet.py ``_drift`` and ``_alerts``).
FINDING = {
    "unsatisfiable": "unsatisfiable",
    "unsatisfiable_pool": "unsatisfiable",
    "pool_offline": "offline_only",
    "expected_online": "offline_only",
    "offline_unheld": "offline_only",
    "pool_degraded": "busy",
    "host_overcommitted": "busy",
}


def incident(kind) -> str | None:
    return INCIDENT.get(kind)


def finding(kind) -> str | None:
    return FINDING.get(kind)
