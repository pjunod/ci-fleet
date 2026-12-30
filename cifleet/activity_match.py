"""Which host activity no CI job and no claim accounts for (the collector's half).

The host agents report logins and heavy process groups outside CI and fleet
ownership (cifleet/activity.py). This module holds them against the active
claims and change intents (cifleet/claims.py `active_claims`, passed in) and
the job placements, and says for each:

  * attributed to a hold: an active claim or intent names its host
    (`host:<name>`) and belongs to the same person. Activity with a known
    non-root user (a login, a user's process) is covered only by a hold whose
    holder login is that user; activity with no such user (a container, a
    system service) is covered by any hold on the host. The agent sees Unix
    users, not sessions; a login the agent saw open with a grant's
    certificate belongs to that grant's claim, and one with the shared deploy
    key, on a host in detect or enforce, to no hold (cifleet/access.py);
  * attributed as `ci_inferred`: a Docker container started while a host-mode
    job with Docker runs on that host, or the Docker daemon working then.
    Host-mode jobs start containers outside their runner's cgroup, so this is
    an inference, and it is named as one;
  * unattributed: everything else, with the CI jobs on that host it competes
    with: the jobs running there, slowed ones marked, and the waiting jobs a
    runner there could take.

It also says, per host, whether activity was observed at all: a host whose
agent predates activity reporting, cannot observe, failed, or is silent is
coverage, not "no activity". And per hold on a host, whether that host is in
use by its holder or idle.

Pure: no I/O and no clock. `previous` carries each unattributed item's first
and last sighting between calls; the result's `seen` is the next call's
`previous`. An item missing for less than LINGER_SECONDS (a dip under the
agent's thresholds, a scan it was cut from) keeps its first sighting.
"""

from __future__ import annotations

import re

STALE_SECONDS = 120  # an observation older than this (agent clock) is not current
LINGER_SECONDS = 120  # an unattributed item unseen this long has ended
SLOW_FACTOR = 1.5  # a running job past 1.5x its median duration is slowed
START_SLACK = 30  # seconds of clock difference allowed between a job's start and a container's
MAX_ITEMS = 200  # items read from one host's report
DOCKER_UNITS = ("docker.service", "containerd.service")
KINDS = frozenset({"session", "service", "container", "user", "process"})
ACCESS_KEYS = frozenset({"shared", "break_glass", "grant", "certificate", "other"})  # cifleet/access.KEY_CLASSES
GRANT = re.compile(r"[0-9a-f]{32}")
TEXT_FIELDS = {"name": 96, "user": 64, "source": 64, "service": 32, "tty": 32, "command": 200, "image": 96}
COVERAGE_WORDS = {
    "observed": "observed",
    "not_reported": "agent predates activity reporting (upgrade it with deploy/install)",
    "unsupported": "the agent cannot observe activity here",
    "failed": "the agent's observation failed",
    "stale": "the last observation is old",
    "no_agent": "no agent reports from this host",
    "excluded": "excluded from activity detection",
}
EXCLUDE_KEY = "activity_excluded"  # a hosts-config entry's reason for keeping the host out of detection


def excluded_hosts(hosts_config: dict, alias=lambda name: name) -> dict[str, str]:
    """Host alias -> why the operator keeps it out of activity detection (a workstation, say).

    Declared in the collector's hosts config, so coverage can be complete without it. A value under
    the key that is not a reason raises; a misspelled key is not an exclusion, so the host stays watched."""
    excluded = {}
    for name, entry in (hosts_config or {}).items():
        if not isinstance(entry, dict) or EXCLUDE_KEY not in entry:
            continue
        reason = entry[EXCLUDE_KEY]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
            raise ValueError(f"hosts.{name}.{EXCLUDE_KEY} must be a reason of 1-200 characters")
        excluded[alias(name)] = reason.strip()
    return excluded


def number(value):
    return value if type(value) in (int, float) and value >= 0 else None


def clean(item) -> dict | None:
    """One reported item with only well-typed, bounded fields; None when it cannot be one."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not 1 <= len(item["id"]) <= 300:
        return None
    if not isinstance(item.get("kind"), str) or item["kind"] not in KINDS:
        return None
    out = {"id": item["id"], "kind": item["kind"]}
    for key, limit in TEXT_FIELDS.items():
        if isinstance(item.get(key), str) and item[key]:
            out[key] = item[key][:limit]
    for key in ("cpu", "memory", "pids"):
        if number(item.get(key)) is not None:
            out[key] = item[key]
    if type(item.get("since")) is int and item["since"] > 0:
        out["since"] = item["since"]
    for key in ("interactive", "remote"):
        if type(item.get(key)) is bool:
            out[key] = item[key]
    fact = item.get("access")
    if isinstance(fact, dict) and fact.get("key") in ACCESS_KEYS:
        out["access"] = {"key": fact["key"]}
        if isinstance(fact.get("grant"), str) and GRANT.fullmatch(fact["grant"]):
            out["access"]["grant"] = fact["grant"]
    return out


def host_resources(claim: dict, alias) -> set[str]:
    out = set()
    for resource in claim.get("resources") or ():
        if isinstance(resource, str) and resource.startswith("host:") and len(resource) > 5:
            out.add(alias(resource[5:]))
    return out


def gaps_of(observed: dict) -> list[str]:
    """What an observation says it could not see."""
    gaps = []
    if observed.get("sessions") in ("unavailable", "partial"):
        gaps.append(f"logins {observed['sessions']} (no session records, or the agent is not root)")
    if observed.get("containers") == "unreadable":
        gaps.append("containers unreadable (the Docker API did not answer)")
    if type(observed.get("omitted")) is int and observed["omitted"] > 0:
        gaps.append(f"{observed['omitted']} more entries than the report holds")
    return gaps


def unseen_kinds(observed: dict) -> list[str]:
    """The item kinds an observation's gaps (gaps_of) could hide: its absence of them proves nothing.

    Without session records a login's scope is not reported as one, and the user managers beside it go
    with them; without the Docker API no container is reported; a cut report may have dropped any kind."""
    if type(observed.get("omitted")) is int and observed["omitted"] > 0:
        return sorted(KINDS)
    unseen = set()
    if observed.get("sessions") in ("unavailable", "partial"):
        unseen.update(("session", "user"))
    if observed.get("containers") == "unreadable":
        unseen.add("container")
    return sorted(unseen)


def coverage(report: dict | None, now: int) -> tuple[str, str]:
    if report is None:
        return "no_agent", COVERAGE_WORDS["no_agent"]
    observed = report.get("activity")
    if not isinstance(observed, dict):
        return "not_reported", COVERAGE_WORDS["not_reported"]
    state = observed.get("state")
    if state in ("unsupported", "failed"):
        return state, str(observed.get("reason") or COVERAGE_WORDS[state])[:200]
    if state != "observed" or not isinstance(observed.get("items"), list):
        return "failed", "the observation is malformed"
    at = observed.get("at")
    received, sent = report.get("received"), report.get("ts")
    # Age on the agent's own clock (its report time minus its scan time), plus the report's delivery age.
    age = ((sent - at) if type(at) is int and type(sent) is int else None)
    if age is None or age > STALE_SECONDS or (type(received) is int and now - received > STALE_SECONDS):
        return "stale", COVERAGE_WORDS["stale"]
    gaps = gaps_of(observed)
    return "observed", "observed" + (f"; {'; '.join(gaps)}" if gaps else "")


def _docker_job(job: dict, runner: dict) -> bool:
    execution = runner.get("execution") if isinstance(runner.get("execution"), dict) else {}
    schemes = execution.get("labels") if isinstance(execution.get("labels"), dict) else {}
    return execution.get("docker") is not False and any(schemes.get(label) == "host" for label in job.get("runs_on") or ())


def _job(job: dict, state: str) -> dict:
    out = {"job_id": job.get("job_id"), "repo": job.get("repo"), "name": job.get("name"), "state": state}
    if state == "running":
        p50, elapsed = job.get("p50"), job.get("elapsed")
        out.update(runner=job.get("runner"), started=job.get("started"), elapsed=elapsed, elapsed_exact=job.get("elapsed_exact", True), p50=p50,
                   slowed=bool(p50 and elapsed and elapsed > SLOW_FACTOR * p50))
    else:
        out.update(pool=job.get("pool"), waited=job.get("waited"))
    return out


def waiting_by_host(runners: list, waiting: list, pools: list) -> dict[str, list[dict]]:
    """Host alias -> the waiting jobs an online runner on that host could take (by the job's pool)."""
    by_name = {runner["name"]: runner for runner in runners}
    pool_hosts = {pool["name"]: {by_name[name]["alias"] for name in pool.get("runners") or ()
                                 if name in by_name and by_name[name].get("online")} for pool in pools}
    out: dict[str, list[dict]] = {}
    for job in waiting:
        for host in sorted(pool_hosts.get(job.get("pool"), ())):
            out.setdefault(host, []).append(job)
    return out


def _covers(claim: dict, item: dict) -> bool:
    """A hold covers its holder's own activity, and activity that belongs to no particular user."""
    user = item.get("user")
    if not user or user == "root":
        return True
    holder = claim.get("holder") if isinstance(claim.get("holder"), dict) else {}
    return holder.get("login") == user


def _sighting(value):
    """(first, last) from a previous `seen` value; anything else counts as never seen."""
    if isinstance(value, dict) and type(value.get("first")) is int and type(value.get("last")) is int:
        return value["first"], value["last"]
    return None


def match(reports: dict, claims: list | None, *, runners: list, running: list, waiting: list, pools: list,
          now: int, previous: dict | None = None, alias=lambda name: name, cloud=frozenset(),
          access_mode=lambda host: "off", grants=None, hosted=lambda runner: True, excluded=None) -> dict:
    """Unattributed and attributed activity per host.

    reports: physical host alias -> that host's freshest host-agent report.
    claims: `active_claims` rows ({id, kind, resources, holder, purpose, expires_at}), or None when the
      ledger could not be read, in which case nothing is attributed to a hold and the result says so.
    runners, running, waiting, pools: the fleet snapshot's (cifleet/fleet.py), runners carrying `alias`.
    access_mode: a host's brokered-access mode (cifleet/access.py); grants: active grant ID -> its claim ID.
      A login session the agent saw open with a grant's certificate belongs to that grant's claim. One opened
      with the shared deploy key, on a host in detect or enforce, is never attributed to a hold: it did not
      come through the broker, whoever holds the host.
    excluded: host alias -> the operator's reason for keeping it out of detection (excluded_hosts). It is
      listed with that reason, nothing it reports is matched, and coverage is complete without it.
    """
    excluded = excluded or {}
    previous = previous if isinstance(previous, dict) else {}
    by_name = {runner["name"]: runner for runner in runners}
    # A runner whose name does not say its host (an ephemeral ci-vm-*, a hand-named runner) names no host:
    # counting it as one would leave coverage incomplete for a machine that does not exist.
    hosts = set(reports) | {runner["alias"] for runner in runners if runner["alias"] not in cloud and hosted(runner)}
    hosts |= set(excluded)
    holders: dict[str, list[dict]] = {}
    for claim in claims or ():
        if isinstance(claim, dict):
            for host in host_resources(claim, alias):
                holders.setdefault(host, []).append(claim)
    jobs_on: dict[str, list[dict]] = {}
    docker_jobs: dict[str, list[dict]] = {}
    for job in running:
        runner = by_name.get(job.get("runner") or "")
        if not runner:
            continue
        jobs_on.setdefault(runner["alias"], []).append(_job(job, "running"))
        if _docker_job(job, runner):
            docker_jobs.setdefault(runner["alias"], []).append(job)
    for host, jobs in waiting_by_host(runners, waiting, pools).items():
        jobs_on.setdefault(host, []).extend(_job(job, "waiting") for job in jobs)

    coverage_rows, unattributed, attributed, seen = [], [], [], {}
    in_use: dict[tuple[str, str], list[str]] = {}
    observed_hosts, partial_hosts = set(), set()
    for host in sorted(hosts):
        report = reports.get(host)
        if host in excluded:
            state, reason = "excluded", f"{COVERAGE_WORDS['excluded']}: {excluded[host]}"
        else:
            state, reason = coverage(report, now)
        row = {"host": host, "coverage": state, "reason": reason}
        if report is not None:
            row["agent"] = report.get("agent")
        if state == "observed":
            observed = report["activity"]
            observed_hosts.add(host)
            row.update(observed_at=observed.get("at"), attribution=observed.get("attribution"),
                       gaps=gaps_of(observed), unseen=unseen_kinds(observed),
                       truncated=type(observed.get("omitted")) is int and observed["omitted"] > 0)
            if row["gaps"]:
                partial_hosts.add(host)
        coverage_rows.append(row)
        if state != "observed":
            continue
        for raw in report["activity"]["items"][:MAX_ITEMS]:
            item = clean(raw)
            if item is None:
                continue
            entry = {key: value for key, value in item.items() if key != "id"}
            entry.update(key=f"{host}/{item['id']}", host=host, agent=report.get("agent"))
            fact = item.get("access") or {}
            if fact.get("key") == "grant" and grants is not None:
                owners = [claim for claim in holders.get(host, ()) if claim.get("id") == grants.get(fact.get("grant"))]
            elif fact.get("key") == "shared" and access_mode(host) in ("detect", "enforce"):
                owners = []
                entry["shared_key"] = True
            else:
                owners = [claim for claim in holders.get(host, ()) if _covers(claim, item)]
            if owners:
                entry["attributed_to"] = [{"kind": c.get("kind"), "id": c.get("id"), "holder": c.get("holder"),
                                           "purpose": c.get("purpose"), "expires_at": c.get("expires_at")}
                                          for c in owners]
                for claim in owners:
                    in_use.setdefault((host, str(claim.get("id"))), []).append(entry["key"])
                attributed.append(entry)
                continue
            inferred = _inferred(item, docker_jobs.get(host, ()))
            if inferred:
                entry["attributed_to"] = [{"kind": "ci_inferred", "job_id": inferred.get("job_id"),
                                           "repo": inferred.get("repo"), "name": inferred.get("name"),
                                           "runner": inferred.get("runner")}]
                attributed.append(entry)
                continue
            sighting = _sighting(previous.get(entry["key"]))
            lasting = sighting and sighting[0] <= now and now - sighting[1] <= LINGER_SECONDS
            entry["unattributed_since"] = sighting[0] if lasting else now
            seen[entry["key"]] = {"first": entry["unattributed_since"], "last": now}
            others = sorted({str(c["holder"].get("login")) for c in holders.get(host, ())
                             if isinstance(c.get("holder"), dict)})
            if others:
                entry["host_held_by"] = others  # held, but not by this activity's user
            competing = jobs_on.get(host, [])
            entry["competing"] = competing[:20]
            entry["contended"] = any(job["state"] == "waiting" or job.get("slowed") for job in competing)
            unattributed.append(entry)
    for key, value in previous.items():
        sighting = _sighting(value)
        if key not in seen and sighting and 0 <= now - sighting[1] <= LINGER_SECONDS:
            seen[key] = {"first": sighting[0], "last": sighting[1]}  # not in this scan; not yet ended

    claim_rows = []
    for host, owners in sorted(holders.items()):
        for claim in owners:
            keys = in_use.get((host, str(claim.get("id"))), [])
            state = "in_use" if keys else "idle" if host in observed_hosts else "unknown"
            claim_rows.append({"id": claim.get("id"), "kind": claim.get("kind"), "host": host,
                               "holder": claim.get("holder"), "purpose": claim.get("purpose"),
                               "expires_at": claim.get("expires_at"), "state": state, "activity": keys})
    unattributed.sort(key=lambda e: (not e["contended"], e["unattributed_since"], e["key"]))
    return {"ledger": "unavailable" if claims is None else "available",
            "complete": (bool(hosts - set(excluded)) and observed_hosts == hosts - set(excluded) and not partial_hosts
                         and claims is not None),
            "hosts": coverage_rows, "unattributed": unattributed, "attributed": attributed,
            "claims": claim_rows, "seen": seen}


def _inferred(item: dict, jobs) -> dict | None:
    """The host-mode Docker job a container or the Docker daemon is working for, if one can be."""
    if item.get("kind") == "container":
        since = item.get("since")
        if type(since) is not int:
            return None
        started = [job for job in jobs if type(job.get("started")) is int and job["started"] - START_SLACK <= since]
        return max(started, key=lambda job: job["started"]) if started else None
    if item.get("kind") == "service" and item.get("name") in DOCKER_UNITS and jobs:
        return jobs[0]
    return None
