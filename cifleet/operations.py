"""Immutable, dated inputs for operations; this milestone has no detectors.

Receive time describes communication, not the age or ordering of agent state.
Only the collector poll thread reduces observations. HTTP intake records
source metadata; renderers and GET handlers never confirm an observation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
import threading
from types import MappingProxyType

MAX_SOURCES = 256
MAX_JSON_BYTES = 16 * 1024
MAX_RECORD_BYTES = 32 * 1024


_SCALAR_TYPES = (str, bool, int, type(None))


def freeze(value, depth=0):
    """Detach nested JSON values, including containers passed by the caller."""
    if depth > 32:
        raise ValueError("operations value is too deeply nested")
    kind = type(value)
    if kind in _SCALAR_TYPES:
        return value
    if kind in (list, tuple):
        return tuple(v if depth < 32 and type(v) in _SCALAR_TYPES else freeze(v, depth + 1) for v in value)
    if kind is dict or isinstance(value, Mapping):
        if any(type(k) is not str and not isinstance(k, str) for k in value):
            raise ValueError("operations object keys must be strings")
        return MappingProxyType({k: v if depth < 32 and type(v) in _SCALAR_TYPES else freeze(v, depth + 1)
                                 for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(v if depth < 32 and type(v) in _SCALAR_TYPES else freeze(v, depth + 1) for v in value)
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError("operations values must be finite JSON data")


def thaw(value):
    kind = type(value)
    if kind in _SCALAR_TYPES or kind is float:
        return value
    if kind is dict or kind is MappingProxyType or isinstance(value, Mapping):
        return {k: v if type(v) in _SCALAR_TYPES or type(v) is float else thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [v if type(v) in _SCALAR_TYPES or type(v) is float else thaw(v) for v in value]
    return value


def json_text(value, limit=MAX_JSON_BYTES):
    text = json.dumps(thaw(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(text.encode("utf-8")) > limit:
        raise ValueError("operations JSON exceeds its byte limit")
    return text


@dataclass(frozen=True)
class ObservationEnvelope:
    observation_id: str
    collector_boot_id: str
    received_at: int
    source_versions: Mapping
    coverage: Mapping
    fleet_snapshot: Mapping
    collector_generation: int
    sequence: int

    def __post_init__(self):
        for name in ("received_at", "collector_generation", "sequence"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "received_at" else 1):
                raise ValueError(f"invalid observation {name}")
        for name in ("observation_id", "collector_boot_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not 1 <= len(value) <= 128:
                raise ValueError(f"invalid observation {name}")
        if len(self.source_versions) > MAX_SOURCES:
            raise ValueError("too many operations sources")
        for name in ("source_versions", "coverage", "fleet_snapshot"):
            if not isinstance(getattr(self, name), Mapping):
                raise ValueError(f"observation {name} must be an object")
            object.__setattr__(self, name, freeze(getattr(self, name)))
        json_text(self.coverage)

    def with_coverage(self, coverage):
        """Replace bounded coverage while sharing already detached immutable facts.

        The public constructor still freezes arbitrary mapping/proxy inputs.
        Only this validated envelope's internal fields are shared here.
        """
        if not isinstance(coverage, Mapping):
            raise ValueError("observation coverage must be an object")
        coverage = freeze(coverage)
        json_text(coverage)
        result = object.__new__(ObservationEnvelope)
        for name in self.__dataclass_fields__:
            object.__setattr__(result, name, coverage if name == 'coverage' else getattr(self, name))
        return result


def detector_projection(classified):
    """Keep detector inputs, without duplicating unrelated console decoration.

    Raw producer facts are retained separately in the same immutable envelope.
    This function neither freezes nor timestamps anything; capture still does both.
    """
    def rows(values, fields):
        return [{key: value[key] for key in fields if key in value} for value in values]
    jobs = classified["jobs"]
    return {
        "projection_version": 1,
        "runners": rows(classified["runners"], ("id", "uuid", "name", "labels", "scope", "scope_repo",
                                              "online", "paused", "expected_offline", "waiting_turn")),
        "jobs": {
            "waiting": rows(jobs["waiting"], ("repo", "run_id", "job_id", "task_id", "runs_on", "flags", "class", "pr", "ready", "ready_exact",
                                                   "awaiting_scheduler", "stale_scheduler_eligibility")),
            "running": rows(jobs["running"], ("repo", "run_id", "task_id", "runs_on", "runner", "runner_uuid", "started", "started_exact")),
        },
        "pools": rows(classified["pools"], ("labels", "repos", "requested", "on_demand_repos",
                                                  "awaiting_scheduler_repos", "scaler")),
    }


def incident_fingerprint(kind, scope, subject):
    return hashlib.sha256(json_text({"kind": kind, "scope": scope, "subject": subject}).encode()).hexdigest()


@dataclass(frozen=True)
class IncidentObservation:
    """Storage input for later detectors, not a detector or a control plan.

    subject is a stable identity (not a display name). An absent observation
    requires fresh evidence and an explicit clear reason. Unknown never clears.
    """
    kind: str
    scope: Mapping
    subject: str
    resource: Mapping
    condition: str
    quality: str = "fresh"
    severity: str = "warn"
    detector_version: str = "1"
    evidence: Mapping = field(default_factory=dict)
    impact: Mapping = field(default_factory=dict)
    clear_reason: str | None = None
    _encoded: Mapping = field(init=False, repr=False, compare=False)
    _fingerprint: str = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        for name in ("kind", "subject", "detector_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not 1 <= len(value) <= 256:
                raise ValueError(f"invalid incident {name}")
        if self.condition not in ("present", "absent", "unknown", "retired"):
            raise ValueError("invalid incident condition")
        if self.quality not in ("fresh", "stale", "unknown"):
            raise ValueError("invalid evidence quality")
        if self.severity not in ("blocking", "warn", "info"):
            raise ValueError("invalid severity")
        if self.condition in ("absent", "retired") and (
                not isinstance(self.clear_reason, str) or not 1 <= len(self.clear_reason) <= 128):
            raise ValueError("resolution requires an explicit reason")
        encoded = {}
        for name in ("scope", "resource", "evidence", "impact"):
            value = getattr(self, name)
            if not isinstance(value, Mapping):
                raise ValueError(f"incident {name} must be an object")
            object.__setattr__(self, name, freeze(value))
            encoded[name] = json_text(getattr(self, name))
        object.__setattr__(self, "_encoded", MappingProxyType(encoded))
        object.__setattr__(self, "_fingerprint", incident_fingerprint(self.kind, self.scope, self.subject))

    @property
    def fingerprint(self):
        return self._fingerprint


class SourceTracker:
    """Bounded latest-source metadata. No credentials, payloads or raw errors.

    All successful legacy agent receipts have unknown resource-state ordering.
    Even a just-received report therefore cannot prove resource recovery.
    """
    def __init__(self, previous=None, *, generation=0):
        self.lock = threading.Lock()
        self.sources = dict(previous or {})
        self.next_version = 0
        self.generation = generation
        self.overflow = False
        self.retired = set()
        self.persisted_keys = set(self.sources)

    def note(self, key, now, *, success, ttl=15, ordering="collector", source_at=None,
             coverage=None):
        if not isinstance(key, str) or not 1 <= len(key) <= 256:
            raise ValueError("invalid operations source key")
        if type(now) is not int or now < 0 or type(ttl) is not int or ttl < 1:
            raise ValueError("invalid source time or TTL")
        if ordering not in ("collector", "unknown") or type(success) is not bool:
            raise ValueError("invalid source provenance")
        # The source shape is internal and explicit; agent timestamps are claims.
        detail = thaw(freeze(coverage or {}))
        json_text(detail)
        with self.lock:
            if key not in self.sources and len(self.sources) >= MAX_SOURCES:
                self.overflow = True
                return
            old = self.sources.get(key, {})
            self.retired.discard(key)
            self.next_version += 1
            self.sources[key] = {
                "received_at": now, "succeeded_at": now if success else old.get("succeeded_at"),
                "source_version": f"{self.generation}:{self.next_version}", "source_at": source_at,
                "status": "ok" if success else "failed", "ordering": ordering,
                "ttl": ttl, "coverage": detail,
            }

    def begin_batch(self, now, active_runs):
        """Retire expired per-run metadata, never a silent host's history.

        active_runs comes from the last applied batch. Failed intake does not
        invent a new active set; retirement itself is persisted by the reducer.
        """
        active = {f"forge:jobs:{run_id}" for run_id in active_runs}
        with self.lock:
            self.overflow = False
            for key, value in list(self.sources.items()):
                if (key.startswith("forge:jobs:") and key not in active
                        and value.get("received_at") is not None
                        and now - value["received_at"] > value.get("ttl", 90)):
                    if key in self.persisted_keys:
                        self.retired.add(key)
                    del self.sources[key]

    def retire_agents(self, agents):
        with self.lock:
            for agent in agents:
                key = f"agent:{agent}"
                if self.sources.pop(key, None) is not None and key in self.persisted_keys:
                    self.retired.add(key)

    def acknowledge_retirement(self, keys, sources):
        with self.lock:
            self.retired.difference_update(keys)
            self.persisted_keys = set(sources)

    def snapshot(self, now):
        with self.lock:
            sources = {}
            for key, value in self.sources.items():
                value = thaw(freeze(value))
                age = now - value["received_at"] if value.get("received_at") is not None else None
                communication = (age is not None and 0 <= age <= value.get("ttl", 15)
                                 and value.get("status") in ("ok", "failed"))
                # Restored source rows remain unknown until a current receipt.
                ordered = value.get("ordering") == "collector"
                value["communication_fresh"] = communication
                value["quality"] = ("fresh" if communication and ordered and value.get("status") == "ok"
                                    else "stale" if age is not None and age > value.get("ttl", 15)
                                    else "unknown")
                sources[key] = value
            return sources, {"source_overflow": self.overflow, "complete": not self.overflow,
                             "retired_sources": sorted(self.retired)}
