"""Jobs › Stats: how finished jobs ended over a window, in buckets of the reader's own days or hours.

Pure functions over rows the store already holds (``Store.finished_outcomes``). One row is one
task, so a re-run job counts once per attempt. A job cancelled or skipped before the forge gave it
a task has no row, so those two counts can be low; the console says so.
"""
from __future__ import annotations

import bisect
import collections
import datetime
import re
import zoneinfo

from .store import _percentiles

OUTCOMES = ("success", "failure", "cancelled", "skipped")
TOP_JOBS = 8
FLOW_STEP = {7: 3 * 3600}  # seconds per flow piece where a whole bucket is too coarse to show a day's rush
FLOW_MIN = 600  # a piece shorter than this so far says nothing about a rate
ZONE = re.compile(r"[A-Za-z0-9_+/-]{1,64}")


def zone(name: str) -> datetime.tzinfo:
    """The IANA zone called `name`; ValueError when this host has none. UTC needs no zone database."""
    if name == "UTC":
        return datetime.timezone.utc
    try:
        if ZONE.fullmatch(name):
            return zoneinfo.ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # unknown, malformed, or a directory of zones ("America")
        pass
    raise ValueError("tz must be an IANA time zone")


def bucket_starts(now: int, days: int, tz: datetime.tzinfo) -> list[int]:
    """The start of each bucket, oldest first, ending with the one `now` is in: the last 24 clock
    hours for one day, else the last `days` calendar days in `tz` (23 or 25 hours long at a clock change)."""
    local = datetime.datetime.fromtimestamp(now, tz)
    if days == 1:
        hour = now - local.minute * 60 - local.second
        return [hour - 3600 * back for back in range(23, -1, -1)]
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    return [int((midnight - datetime.timedelta(days=back)).timestamp()) for back in range(days - 1, -1, -1)]


def summarize(rows, starts: list[int]) -> dict:
    """Totals, buckets, timing and the jobs that failed most, from
    (stopped, status, started, ready, stop_exact, repo, name) rows at or after ``starts[0]``.
    ``estimated`` counts the jobs whose stop was not measured: their bucket is that estimate's."""
    buckets = [dict.fromkeys(OUTCOMES, 0) for _ in starts]
    jobs: dict = collections.defaultdict(lambda: dict.fromkeys(OUTCOMES, 0))
    waits, runs, estimated = [], [], 0
    for stopped, status, started, ready, stop_exact, repo, name in rows:
        buckets[bisect.bisect_right(starts, stopped) - 1][status] += 1
        jobs[(repo or "", name or "")][status] += 1
        estimated += not stop_exact
        if started and ready and status != "skipped":  # as Store.waits_by_pool: a skipped job waited for nothing
            waits.append(max(0, started - ready))
        if status == "success" and started and stop_exact:  # an estimated stop is no duration evidence
            runs.append(max(0, stopped - started))
    worst = sorted((item for item in jobs.items() if item[1]["failure"]),
                   key=lambda item: (-item[1]["failure"], item[0]))[:TOP_JOBS]
    return {"totals": {status: sum(bucket[status] for bucket in buckets) for status in OUTCOMES},
            "buckets": [{"start": start, **bucket} for start, bucket in zip(starts, buckets)],
            "estimated": estimated, "wait": _percentiles(waits), "run": _percentiles(runs),
            "jobs": [{"repo": repo, "name": name, **counts} for (repo, name), counts in worst]}


def flow(rows, waiting, starts: list[int], now: int, days: int, oldest: int | None) -> list[dict]:
    """How fast jobs finished and how many waited, over the window's buckets or finer pieces of them.

    ``rows`` as in ``summarize``; ``waiting`` is (minute, jobs waiting in every pool), or None when
    that is not known for this reader's repository. ``finished`` is succeeded plus failed jobs per
    hour, over the time the piece has lasted: None while that is too short, or before the records
    start. ``waiting`` is the mean and ``peak`` the most of the sampled minutes, None without any."""
    pieces = []
    for start, end in zip(starts, [*starts[1:], now + 1]):
        step = FLOW_STEP.get(days, end - start)
        # A day of a clock change has 23 or 25 hours: its last piece is shorter, never merged into the next day.
        pieces += [(at, min(at + step, end)) for at in range(start, end, step)]
    firsts = [at for at, _ in pieces]
    counts, samples = [0] * len(pieces), [[] for _ in pieces]
    for stopped, status, *_ in rows:
        if status in ("success", "failure"):
            counts[bisect.bisect_right(firsts, stopped) - 1] += 1
    for minute, jobs in waiting or ():
        samples[max(0, bisect.bisect_right(firsts, minute * 60) - 1)].append(jobs)
    out = []
    for (start, end), count, seen in zip(pieces, counts, samples):
        begin = max(start, oldest) if oldest is not None else end
        lasted = min(end, now) - begin
        out.append({"start": start, "end": end if end <= now else None,
                    "finished": round(count * 3600 / lasted, 1) if lasted >= FLOW_MIN else None,
                    "waiting": round(sum(seen) / len(seen), 1) if seen else None,
                    "peak": max(seen) if seen else None})
    return out
