"""Publish aggregate artifact evidence from owner-supplied, read-only inputs."""

from __future__ import annotations

import argparse
import collections
from decimal import Decimal, InvalidOperation
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from .action_protocol import decoded
from .artifact_storage import (ALLOCATION_TAG, BILLING_FRESH_S, BUCKET, CHECK_FRESH_S, DOCUMENT_LIMIT,
                               MONTHLY_BUDGET_USD, OWNER_FRESH_S, PREFIX, REGION, _billing, _count,
                               _freshness, _migration, _read_document)

TAG_KEY, TAG_VALUE = ALLOCATION_TAG.split("=")
RESULTS = {"copied": "copied", "already_verified": "already_verified", "source_issue": "issues", "fatal": "issues"}


def observed_at(value):
    timestamp = dt.datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("timestamps require an explicit time zone")
    return timestamp.timestamp()


def aggregate_copy(source, total_objects, total_bytes):
    """Consume one copy receipt. Ignore a partial line from a writer still appending."""
    progress = None
    seen, destinations = set(), set()
    counts = collections.Counter()
    fatal = summarized = duplicate_destination = False
    for sequence, line in enumerate(iter(lambda: source.readline(16385), b""), 1):
        if len(line) > 16384:
            raise ValueError("oversized copy receipt row")
        if not line.endswith(b"\n"):
            break
        row = json.loads(line)
        event = row["event"]
        at = observed_at(row["time"])
        if event == "begin":
            if (progress is not None or row.get("mode") != "copy" or row.get("bucket") != BUCKET
                    or row.get("prefix") != PREFIX or row.get("region") != REGION or not _count(row.get("through_id"))):
                raise ValueError("receipt must cover one copy to the dedicated target")
            progress = dict(state="running", started_at=at, observed_at=at, through_id=row["through_id"],
                            total_objects=total_objects, total_bytes=total_bytes, receipt_sequence=sequence)
            continue
        if (progress is None or summarized or (fatal and event != "summary")
                or at < progress["observed_at"]):
            raise ValueError("unexpected copy receipt sequence")
        progress["observed_at"] = at
        progress["receipt_sequence"] = sequence
        if event == "summary":
            if row.get("through_id") != progress["through_id"] or row.get("status") not in ("ok", "incomplete"):
                raise ValueError("invalid copy summary")
            summarized = True
            summary_counts = row.get("counts")
            if duplicate_destination:
                progress.update(state="failed", receipt_issue="duplicate_destination")
            elif (row["status"] != "ok" or counts["issues"] or not isinstance(summary_counts, dict)
                    or any(_count(summary_counts.get(key, 0)) != counts[key] for key in ("copied", "already_verified"))
                    or any(_count(summary_counts.get(key, 0)) != 0 for key in ("source_issue", "fatal"))
                    or _count(row.get("checked_bytes")) != counts["verified_bytes"]):
                progress.update(state="failed", receipt_issue="receipt_incomplete")
            elif total_objects is None or total_bytes is None:
                progress.update(state="failed", receipt_issue="totals_unavailable")
            elif len(destinations) != total_objects or counts["verified_bytes"] != total_bytes:
                progress.update(state="failed", receipt_issue="totals_mismatch")
            else:
                progress["state"] = "complete"
        elif event in RESULTS:
            if event in ("copied", "already_verified"):
                artifact, size = row.get("artifact_id"), row.get("size_bytes")
                key = row.get("key")
                if not _count(artifact) or artifact > progress["through_id"] or artifact in seen or _count(size) is None:
                    raise ValueError("invalid verified artifact receipt")
                if not isinstance(key, str) or not key.startswith(PREFIX) or not len(PREFIX) < len(key) <= 1024:
                    raise ValueError("invalid verified artifact destination")
                seen.add(artifact)
                if key in destinations:
                    duplicate_destination = True
                    counts["issues"] += 1
                    continue
                destinations.add(key)
                counts["verified_bytes"] += size
            counts[RESULTS[event]] += 1
            if event == "fatal":
                fatal = True
                progress.update(state="failed", receipt_issue="receipt_incomplete")
        else:
            raise ValueError("unknown copy receipt event")
    if progress is None:
        return None
    return dict(progress, **{key: counts[key] for key in ("copied", "already_verified", "issues", "verified_bytes")})


def money(spend):
    if isinstance(spend, dict) and spend.get("Unit") == "USD":
        try:
            amount = Decimal(spend.get("Amount", ""))
            if amount.is_finite() and abs(amount) < 10**12:
                return float(amount)
        except (InvalidOperation, TypeError, ValueError):
            pass
    return None


def budget_evidence(response, at):
    budget = response["Budget"]
    tags = (budget.get("FilterExpression") or {}).get("Tags")
    current_filter = (set(budget.get("FilterExpression") or {}) == {"Tags"}
                      and isinstance(tags, dict) and tags.get("Key") == TAG_KEY and tags.get("Values") == [TAG_VALUE]
                      and tags.get("MatchOptions", ["EQUALS"]) in (["EQUALS"], ["EQUALS", "CASE_SENSITIVE"]))
    legacy_filter = budget.get("CostFilters") == {"TagKeyValue": [f"user:{TAG_KEY}${TAG_VALUE}"]}
    if (budget.get("TimeUnit") != "MONTHLY" or budget.get("BudgetType") != "COST"
            or money(budget.get("BudgetLimit")) != MONTHLY_BUDGET_USD or not (current_filter or legacy_filter)):
        raise ValueError("budget must be the monthly USD overflow allocation budget")
    spend = budget.get("CalculatedSpend") or {}
    return {
        "source": "aws_budgets", "observed_at": at,
        "period": dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%Y-%m"),
        "allocation_tag": ALLOCATION_TAG, "currency": "USD", "limit": MONTHLY_BUDGET_USD,
        "actual": money(spend.get("ActualSpend")), "forecast": money(spend.get("ForecastedSpend")),
    }


def publish(target, value):
    """Write a single complete, sanitized document for the unprivileged collector."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".artifact-evidence-",
                                         dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(value, output, allow_nan=False)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _receive_copy(raw, now, *, fresh_only=True):
    if not isinstance(raw, dict) or raw.get("state") not in ("running", "complete", "failed"):
        return None
    fields = ("state", "observed_at", "through_id", "copied", "already_verified", "issues", "verified_bytes",
              "total_objects", "total_bytes", "receipt_issue")
    copy = _migration(raw, now)
    sequence = _count(raw.get("receipt_sequence"))
    started = _freshness(raw.get("started_at"), now, OWNER_FRESH_S)["observed_at"]
    if (started is None or not copy["observed_at"] or not started <= copy["observed_at"] <= now + 10
            or not sequence or not copy["through_id"]
            or (fresh_only and copy["state"] == "running" and copy["freshness"] != "fresh")
            or any(copy[key] is None for key in ("copied", "already_verified", "issues", "verified_bytes"))):
        return None
    if copy["state"] == "complete" and (copy["issues"] or copy["receipt_issue"]
            or copy["total_objects"] != copy["copied"] + copy["already_verified"]
            or copy["total_bytes"] != copy["verified_bytes"]):
        return None
    return {key: copy[key] for key in fields} | {"started_at": started, "receipt_sequence": sequence}


def _receive_budget(raw, now, *, fresh_only=True):
    if not isinstance(raw, dict):
        return None
    timestamp = _freshness(raw.get("observed_at"), now, BILLING_FRESH_S)["observed_at"]
    if timestamp is None or timestamp > now + 10:
        return None
    budget = _billing(raw, now if fresh_only else timestamp)
    if budget["freshness"] == "unknown" or (fresh_only and budget["freshness"] != "fresh"):
        return None
    return {key: budget[key] for key in ("observed_at", "period", "actual", "forecast")} | {
        "source": "aws_budgets", "allocation_tag": ALLOCATION_TAG, "currency": "USD", "limit": MONTHLY_BUDGET_USD,
    }


def receive_snapshot(target, data, now):
    """Accept an owner projection under one lock and never rewind any source."""
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("invalid artifact snapshot")
    # The forge host's agent may report the backend instead, so a projection can omit it.
    has_backend = "active_backend" in data or "observed_at" in data
    backend = data.get("active_backend")
    observation = _freshness(data.get("observed_at"), now, CHECK_FRESH_S)
    at = observation["observed_at"]
    if has_backend and backend not in ("local", "s3"):
        raise ValueError("invalid backend fact")
    if has_backend and (at is None or at > now + 10):
        raise ValueError("invalid backend observation time")
    # The coordinator owns the runtime directory and the receiver is its sole writer.
    with target.with_name(target.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = _read_document(target)
        last_backend = previous.get("active_backend")
        last = _freshness(previous.get("observed_at"), now, CHECK_FRESH_S)["observed_at"]
        if last_backend not in ("local", "s3"):
            last = None
        backend_error = None
        if not has_backend:
            backend_error = "no newer artifact evidence"
        elif observation["freshness"] != "fresh":
            backend_error = "stale backend fact"
        elif last is not None and (at < last or (at == last and backend != last_backend)):
            backend_error = "out-of-order backend fact"
        if has_backend and backend_error and last is None:
            raise ValueError(backend_error)
        if backend_error:
            backend, at = last_backend, last
        accepted = {"schema_version": 1}
        if at is not None:
            accepted.update(active_backend=backend, observed_at=at)
        owner_changed = False
        for key, normalize in (("migration", _receive_copy), ("billing", _receive_budget)):
            latest = normalize(data.get(key), now)
            old = normalize(previous.get(key), now, fresh_only=False)
            if source := _newest_source(key, latest, old):
                accepted[key] = source
                owner_changed |= source != old
        # Copy receipt progression and the monthly AWS budget are bound to the
        # fixed artifact target and allocation independently of Forgejo's backend.
        if backend_error and not owner_changed:
            raise ValueError(backend_error)
        publish(target, accepted)


def _newest_source(key, latest, old):
    if not latest or not old:
        return latest or old
    if key == "billing":
        return latest if latest["observed_at"] > old["observed_at"] else old
    if latest["observed_at"] < old["observed_at"]:
        return old
    if latest["started_at"] != old["started_at"]:
        return latest if latest["started_at"] > old["started_at"] else old
    if latest["through_id"] != old["through_id"]:
        return old
    receipt_fields = ("copied", "already_verified", "issues", "verified_bytes")
    if old["state"] == "running":
        advances = latest["receipt_sequence"] > old["receipt_sequence"] and all(
            latest[field] >= old[field] for field in receipt_fields)
        return latest if advances else old
    same_boundary = (latest["observed_at"] == old["observed_at"]
                     and latest["receipt_sequence"] == old["receipt_sequence"]
                     and all(latest[field] == old[field] for field in receipt_fields))
    totals_issues = ("totals_unavailable", "totals_mismatch")
    comparable = all(copy["state"] == "complete" or copy["receipt_issue"] in totals_issues
                     for copy in (old, latest))
    if not (same_boundary and comparable):
        return old

    # A terminal receipt proves the transfer, while expected totals come
    # from the owner. Conflicting asserted scopes must withdraw completion.
    totals = ("total_objects", "total_bytes")
    if any(old[key] is not None and latest[key] is not None and old[key] != latest[key] for key in totals):
        return dict(old, state="failed", receipt_issue="totals_conflict", total_objects=None, total_bytes=None)
    expected = {key: old[key] if old[key] is not None else latest[key] for key in totals}
    if None in expected.values():
        return dict(old, state="failed", receipt_issue="totals_unavailable", **expected)
    complete = (not old["issues"] and expected["total_objects"] == old["copied"] + old["already_verified"]
                and expected["total_bytes"] == old["verified_bytes"])
    return dict(old, state="complete" if complete else "failed",
                receipt_issue=None if complete else "totals_mismatch", **expected)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--accept-stdin", action="store_true", help="accept a sanitized owner projection")
    parser.add_argument("--backend", choices=("local", "s3"))
    parser.add_argument("--backend-observed", type=observed_at)
    parser.add_argument("--copy-receipt", type=Path)
    parser.add_argument("--total-objects", type=int)
    parser.add_argument("--total-bytes", type=int)
    parser.add_argument("--budget-response", type=Path)
    parser.add_argument("--budget-observed", type=observed_at)
    args = parser.parse_args(argv)
    if args.accept_stdin:
        if any(value is not None for value in (args.backend, args.backend_observed, args.copy_receipt, args.total_objects,
                                               args.total_bytes, args.budget_response, args.budget_observed)):
            parser.error("--accept-stdin accepts only --output")
        try:
            receive_snapshot(args.output, decoded(sys.stdin.buffer.read(DOCUMENT_LIMIT + 1), DOCUMENT_LIMIT), time.time())
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            parser.exit(1, "Artifact snapshot was refused. Check its schema, observation times and destination.\n")
        return
    if (args.backend is None) != (args.backend_observed is None):
        parser.error("--backend and --backend-observed must be used together")
    if args.backend is None and args.copy_receipt is None and args.budget_response is None:
        parser.error("supply --backend, --copy-receipt or --budget-response, or use --accept-stdin")
    if (args.budget_response is None) != (args.budget_observed is None):
        parser.error("--budget-response and --budget-observed must be used together")
    if any(value is not None and _count(value) is None for value in (args.total_objects, args.total_bytes)):
        parser.error("copy totals must be nonnegative integers")
    data = {"schema_version": 1}
    if args.backend is not None:
        data.update(active_backend=args.backend, observed_at=args.backend_observed)
    if args.copy_receipt:
        try:
            with args.copy_receipt.open("rb") as source:
                data["migration"] = aggregate_copy(source, args.total_objects, args.total_bytes)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            print("Copy receipt unavailable. Publishing other artifact evidence.", file=sys.stderr)
    if args.budget_response:
        try:
            with args.budget_response.open("rb") as source:
                raw = source.read(65537)
            if len(raw) > 65536:
                raise ValueError("oversized budget response")
            data["billing"] = budget_evidence(json.loads(raw), args.budget_observed)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            print("AWS budget response unavailable. Publishing other artifact evidence.", file=sys.stderr)
    try:
        publish(args.output, data)
    except OSError:
        parser.exit(1, "Artifact evidence could not be published. Check the owner inputs and output path.\n")


if __name__ == "__main__":
    main()
