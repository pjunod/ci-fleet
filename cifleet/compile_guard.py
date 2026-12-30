"""The collector's side of the compile queue bound, for clients that predate it.

`ci-fleet compile submit` refuses a compile while MAX_WAITING others wait to
start, and cancels its own run when it stops waiting. Sessions run the CLI
from their own checkouts, so an old copy still dispatches without either
check. Each poll the collector applies the same bound to the waiting compile
runs it already reads, with ci-fleet's own forge identity:

- a compile still not started after MAX_WAIT_MINUTES has no waiter left;
- of the rest, the MAX_WAITING dispatched first keep their places, and later
  ones are cancelled, as a current client would have refused or withdrawn them.

Only runs of the compile workflow whose title is a compile ID are touched.
The collector reads one page of waiting runs per status (the newest), so it
may see fewer compiles than wait; every run beyond the earliest MAX_WAITING it
sees is also beyond the earliest MAX_WAITING overall, so it never cancels one
that should keep its place.
"""

from __future__ import annotations

from datetime import datetime

from .compile_cli import ID, MAX_WAIT_MINUTES, MAX_WAITING, WORKFLOW

NOT_STARTED = ("waiting", "blocked")


def created(run: dict) -> float | None:
    """When the run was created, in epoch seconds; None without a zoned time (never aged)."""
    stamp = run.get("created") or run.get("created_at")
    if not isinstance(stamp, str):
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo is not None else None


def is_waiting_compile(run: dict) -> bool:
    title = run.get("title")
    workflow = run.get("workflow_id")
    return (isinstance(run, dict) and run.get("status") in NOT_STARTED and type(run.get("id")) is int
            and isinstance(title, str) and title.startswith("Compile ")
            and ID.fullmatch(title.removeprefix("Compile ")) is not None
            and (workflow is None or workflow == WORKFLOW))


def excess(runs, now: float) -> list[tuple[dict, str]]:
    """The waiting compile runs to cancel, each with the reason, earliest first."""
    waiting = sorted((run for run in runs if is_waiting_compile(run)), key=lambda run: run["id"])
    out, kept = [], 0
    for run in waiting:
        made = created(run)
        if made is not None and now - made > MAX_WAIT_MINUTES * 60:
            out.append((run, f"not started after {MAX_WAIT_MINUTES // 60} h, so no submitter is still waiting"))
        elif kept < MAX_WAITING:
            kept += 1
        else:
            out.append((run, f"{MAX_WAITING} earlier compiles are still waiting to start; "
                             "a current `ci-fleet compile submit` would have refused it"))
    return out
