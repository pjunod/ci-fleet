"""Batch execution: several requested heads tested in one heavy-lane run.

When the controller is engaged (mode Auto or On, not paused), a lane request
queues instead of labelling its PR. A batch departs when at least two are
queued and no other batch is in flight: ci-fleet builds `lane-batch/b-<id>` (a
main commit with each member head merged in, cifleet/lane_git.py), opens a PR
for it with its own forge identity and adds the lane label, so plurx's
ordinary requested lane runs once on that tree with every receipt family bound
to that PR as usual.

  green  each member head still current gets the commit status
         `main fast lane / Main promotion gate (batch)` naming the run, the batch
         PR and its head; plurx's land accepts it only after checking that run
         (docs/ci/REQUESTED-LANE.md, "Batches"). The member's request is PASSED.
  red    the batch splits in half. Halves run side by side when `borrow_slots`
         is on; otherwise in turn, and a half red by elimination is not run, only
         its halves. A single PR is always run alone (an ordinary solo request)
         before it is FAILED. Both first halves failing the same job raises
         suspect main: batching trips and every member runs solo.
  lost   (cancelled, never started) re-dispatched `redispatches` times, then the
         batch dissolves and every member runs solo.

A seat whose head moves, whose PR closes or that leaves costs only its own
seat. When batching stops being live (disengaged, tripped, stale, paused, Off),
queued requests run solo; batches in flight finish. The batch is a test run,
never a landing vehicle: its PR is closed unmerged and its branch deleted.

`actions` is the forge side (the collector's BatchForge, a fake in tests):
build, push, open_pr, label, close, status, cancel, run_url. `label` adopts a
requested run already going on the head, or raises lane.HeadNotReady while the
forge has not processed the head. A seat sent solo, or a batch node, then keeps
its place and asks again on the next poll; that is not a failed dispatch. One
the forge leaves unprocessed for `no_run_minutes` gives up: the seat goes lost
and the batch dissolves, as a label with no run would have.
"""

from __future__ import annotations

import json

from . import lane as lane_mod

CONTEXT = "main fast lane / Main promotion gate (batch)"
DISPATCH_TRIES = 3  # a node that cannot be built, pushed, opened or labelled this often dissolves to solo
RUNNING = ("pending", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS lane_batches (
    id INTEGER PRIMARY KEY, root INTEGER, parent INTEGER, label TEXT NOT NULL, repo TEXT NOT NULL,
    members TEXT NOT NULL, base TEXT, head TEXT, branch TEXT, pr INTEGER, run_floor INTEGER, run_id INTEGER,
    run_index INTEGER, state TEXT NOT NULL, reason TEXT, redispatches INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL, departed INTEGER, labelled INTEGER, settled INTEGER, failed_jobs TEXT,
    wait_for INTEGER, failures INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0, gate_green_at INTEGER);
CREATE INDEX IF NOT EXISTS lane_batches_state ON lane_batches(state);
CREATE INDEX IF NOT EXISTS lane_batches_root ON lane_batches(root);
"""


def name(node: dict) -> str:
    return f"b-{node['root']}" + ("" if node["label"] == "root" else f" {node['label']}")


def branch_of(node: dict) -> str:
    return f"lane-batch/b-{node['root']}" + ("" if node["label"] == "root" else f"-{node['label']}")


def receipt(node: dict, mates: list[int]) -> str:
    """The status description plurx's land parses (validation/landing.py); at most 255 characters."""
    # The id is the batch PR's branch after lane-batch/: land checks the two match (b-12, b-12-A, ...).
    ident = branch_of(node)[len("lane-batch/"):]
    text = f"ci-fleet batch {ident}: run {node['run_id']} of #{node['pr']} at {node['head']} green"
    listed = []
    for pr in mates:  # as many mates as fit in the forge's 255 characters; land's grammar has no ellipsis
        candidate = text + " · with " + " ".join(f"#{p}" for p in listed + [pr])
        if len(candidate) > 255:
            break
        listed.append(pr)
    return text + (" · with " + " ".join(f"#{p}" for p in listed) if listed else "")


class Batches:
    def __init__(self, lane, actions):
        self.lane = lane
        self.store = lane.store
        self.actions = actions
        self.errors: dict = {}
        self.pruned = 0
        with self.store.lock:
            self.store.db.executescript(SCHEMA)
            columns = {row[1] for row in self.store.db.execute("PRAGMA table_info(lane_batches)")}
            if "verified_green_run_id" not in columns:
                self.store.db.execute("ALTER TABLE lane_batches ADD COLUMN verified_green_run_id INTEGER")
            if "deferred_at" not in columns:
                self.store.db.execute("ALTER TABLE lane_batches ADD COLUMN deferred_at INTEGER")

    # -- storage ----------------------------------------------------------------
    def node(self, node_id: int | None) -> dict | None:
        return _decode(self.store.one("SELECT * FROM lane_batches WHERE id=?", (node_id,))) if node_id else None

    def nodes(self, *, root: int | None = None, states=None, limit: int = 200) -> list[dict]:
        sql, args, where = "SELECT * FROM lane_batches", [], []
        if root is not None:
            where.append("root=?"); args.append(root)
        if states:
            where.append("state IN (%s)" % ",".join("?" * len(states))); args.extend(states)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [_decode(r) for r in self.store.rows(sql, args)]

    def _insert(self, values: dict) -> dict:
        values = {k: json.dumps(v) if isinstance(v, list) else v for k, v in values.items()}
        cursor = self.store.execute(f"INSERT INTO lane_batches({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                                    list(values.values()))
        node_id = cursor.lastrowid
        if values.get("root") is None:
            self.store.execute("UPDATE lane_batches SET root=? WHERE id=?", (node_id, node_id))
        return self.node(node_id)

    def _set(self, node: dict, **values) -> dict:
        values = {k: json.dumps(v) if isinstance(v, list) else v for k, v in values.items()}
        self.store.execute(f"UPDATE lane_batches SET {','.join(f'{k}=?' for k in values)} WHERE id=?",
                           list(values.values()) + [node["id"]])
        return self.node(node["id"])

    def _seat(self, request: dict, now: int, **values) -> None:
        if "state" in values and values["state"] != request["state"]:
            values.setdefault("state_at", now)
        self.store.update(request["id"], values)

    def _event(self, now: int, kind: str, node: dict | None = None, request: dict | None = None, **payload) -> None:
        if node:
            payload = dict(batch=node["root"], node=node["id"], label=node["label"], pr=node.get("pr"), **payload)
        self.store.event(now, kind, request=request, repo=(node or {}).get("repo"), payload=payload)

    def members(self, node: dict) -> list[dict]:
        return [r for r in (self.store.request(i) for i in node["members"]) if r]

    # -- what the request path asks -------------------------------------------------
    def live(self) -> bool:
        """Requests queue for a batch only while batching is engaged, not Off and not paused."""
        mode = self.lane.mode()
        return mode["mode"] != "off" and not mode.get("paused") and (self.lane.state or {}).get("state") == "engaged"

    def in_flight(self) -> list[dict]:
        return self.nodes(states=RUNNING)

    # -- one poll ---------------------------------------------------------------------
    def step(self, by_key: dict, watched: set, now: int, confirm_closed=None, verified_heads=None) -> None:
        """Advance every batch, resume any half-done forge step, and depart or release the queue.

        Every forge write is recorded as it happens and every step is safe to
        repeat, so a failure anywhere is retried on the next poll; a seat that
        ends up without a live batch always runs solo.
        """
        for node in sorted(self.nodes(states=("running",)), key=lambda n: n["id"]):
            if node["repo"] in watched:
                self._guard(self._advance, node, by_key, now, confirm_closed, verified_heads or {})
        for node in sorted(self.nodes(states=("pending",)), key=lambda n: n["id"]):
            if node["repo"] in watched:
                self._guard(self._resolve, node, by_key, now)
        for node in self.store.rows("SELECT id FROM lane_batches WHERE closed=0 AND (pr IS NOT NULL OR branch IS NOT NULL) "
                                    "AND state NOT IN ('pending','running')"):
            self._guard(self._close, self.node(node["id"]))
        for request in self._stranded():
            if request["repo"] in watched:
                self._guard(self._solo, request, by_key.get((request["repo"], request["pr"])), now,
                            f"batch b-{request['batch_id']} ended without a verdict for this head: running solo")
        settings = self.lane.settings()
        live = self.live()
        for request in self._queued():
            if request["repo"] not in watched:
                continue
            waited = now - request["requested_at"]
            if not live or waited >= settings["max_queue_minutes"] * 60:
                why = (f"waited {waited // 60} min for a batch: running solo" if live
                       else "batching is not engaged: running solo")
                self._guard(self._solo, request, by_key.get((request["repo"], request["pr"])), now, why)
        if live:
            self._guard(self._depart, by_key, watched, now)
        if now - self.pruned >= 3600:
            self.pruned = now
            self.store.execute("DELETE FROM lane_batches WHERE settled IS NOT NULL AND settled<? AND closed=1",
                               (now - lane_mod.KEEP["requests"],))

    def _guard(self, fn, *args):
        """One forge failure stops that step only; the next poll retries it. Repeats are journalled once."""
        subject = args[0].get("id") if args and isinstance(args[0], dict) else None
        key = (fn.__name__, subject)
        try:
            fn(*args)
        except Exception as error:  # noqa: BLE001
            text = repr(error)[:300]
            if self.errors.get(key) != text:
                self.errors[key] = text
                self.store.event(int(self.lane.clock()), "batch_error",
                                 payload={"step": fn.__name__, "subject": subject, "error": text})
        else:
            self.errors.pop(key, None)

    def _queued(self) -> list[dict]:
        return [lane_mod._decode(r) for r in self.store.rows(
            "SELECT * FROM lane_requests WHERE state='queued' ORDER BY priority DESC, id")]

    def _stranded(self) -> list[dict]:
        """Boarded seats no pending or running node holds: a split, dissolve or dispatch stopped half way."""
        live = {}
        for node in self.nodes(states=RUNNING, limit=1000):
            for member in node["members"]:
                live[member] = node
        return [lane_mod._decode(r) for r in self.store.rows("SELECT * FROM lane_requests WHERE state='boarded'")
                if r["id"] not in live]

    # -- departure ----------------------------------------------------------------
    def _depart(self, by_key: dict, watched: set, now: int) -> None:
        if self.in_flight():
            return  # one batch tree at a time: the batch slot is busy
        by_repo: dict = {}
        for request in self._queued():
            if request["repo"] in watched:
                by_repo.setdefault(request["repo"], []).append(request)
        ready = [group for group in by_repo.values() if len(group) >= 2]
        if not ready:
            return
        group = min(ready, key=lambda g: min(r["requested_at"] for r in g))  # the longest-waiting repository
        size = max(2, (self.lane.state or {}).get("size") or 2)
        members = group[:size]
        node = self._insert({"root": None, "parent": None, "label": "root", "repo": members[0]["repo"],
                             "members": [r["id"] for r in members], "state": "pending", "created": now})
        for request in members:
            self._seat(request, now, state="boarded", batch_id=node["id"], reason=f"boarding batch b-{node['id']}")
        self._resolve(node, by_key, now)

    def _resolve(self, node: dict, by_key: dict, now: int) -> None:
        """A pending node: wait for the half ahead of it, be eliminated, or dispatch (retried until it works)."""
        ahead = self.node(node.get("wait_for"))
        if ahead and ahead["state"] in RUNNING:
            return
        parent = self.node(node["parent"])
        if ahead and ahead["state"] == "green" and parent and parent["state"] in ("red", "eliminated"):
            self._eliminate(node, by_key, now)
            return
        try:
            self._dispatch(node, by_key, now)
        except lane_mod.HeadNotReady as error:
            self._not_ready(node, now, error.reason, by_key)  # the forge's delay, not a failed dispatch
        except Exception:
            node = self._set(node, failures=(node.get("failures") or 0) + 1)
            if node["failures"] >= DISPATCH_TRIES:
                self.dissolve(node["root"], now, f"{name(node)} could not be dispatched {DISPATCH_TRIES} times", by_key=by_key)
            raise

    def _dispatch(self, node: dict, by_key: dict, now: int) -> None:
        """Build, push, open the PR and label it. Each result is stored as it happens, so a retry resumes."""
        if node.get("head") is None:
            seats = [r for r in self.members(node) if r["state"] == "boarded"]
            built = self.actions.build(node["repo"], [(r["pr"], r["head"]) for r in seats], name(node),
                                       self.lane.config["solo_paths"])
            by_pr = {r["pr"]: r for r in seats}
            for pr in built["moved"]:
                self._seat(by_pr[pr], now, state="stale", reason="head moved after the request")
                self.store.event(now, "stale", request=by_pr[pr], payload={"batch": node["root"]})
            for conflict in built["conflicts"]:
                request, other = by_pr[conflict["pr"]], conflict["with"]
                reason = (f"does not merge with #{other}, which is ahead of it: rebase after #{other} lands, then request again"
                          if other else "does not merge with main: rebase, then request again")
                self._seat(request, now, state="conflicts", reason=reason)
                self.store.event(now, "conflicts", request=request, payload={"batch": node["root"], "with": other})
            for pr in built.get("solo", []):
                # It changes the lane itself (workflows, validation): judged in a batch, its mates would be judged
                # by its rules and it by theirs, so it always runs alone.
                self._solo(by_pr[pr], by_key.get((node["repo"], pr)), now,
                           "it changes the lane's own workflow or validation: running solo")
            merged = [by_pr[pr] for pr in built["merged"]]
            if len(merged) < 2:
                for request in merged:  # a root's lone seat waits for the next batch; a half's runs alone
                    if node["label"] == "root":
                        self._seat(request, now, state="queued", batch_id=None, reason="queued for a batch")
                    else:
                        self._solo(request, by_key.get((request["repo"], request["pr"])), now,
                                   "the only seat left in its half: verifying it alone")
                self._set(node, state="empty", settled=now, closed=1, members=[r["id"] for r in merged],
                          reason="fewer than two seats merged")
                return
            node = self._set(node, members=[r["id"] for r in merged], base=built["base"], head=built["head"],
                             branch=branch_of(node))
        seats = self.members(node)
        if node.get("pr") is None:
            self.actions.push(node["repo"], node["head"], node["branch"])
            node = self._set(node, pr=self.actions.open_pr(node["repo"], node["branch"], *self._text(node, seats)))
        floor = self.actions.label(node["repo"], node["pr"], node["head"])
        node = self._set(node, run_floor=floor, state="running", departed=node.get("departed") or now,
                         labelled=now, deferred_at=None, reason="lane run starting")
        for request in seats:
            if request["state"] == "boarded":
                self._seat(request, now, reason=f"BOARDED batch {name(node)} (#{node['pr']}) with "
                                                + " ".join(f"#{r['pr']}" for r in seats if r["id"] != request["id"]))
        self._event(now, "departed", node, prs=[r["pr"] for r in seats], base=node["base"], head=node["head"])

    def _text(self, node: dict, seats: list[dict]) -> tuple[str, str]:
        """A batch PR plurx's paperwork accepts: a Changelog line and the members' Regression-Test lines.

        The title is not corrective (no fix:/perf:), but a member's fix commits make
        the batch corrective, so every member's Regression-Test lines are carried
        over. Manual-Source-Gate and Paperwork-Continuation lines are never copied:
        they change what the lane runs (plurx docs/ci/REQUESTED-LANE.md, "Batches").
        """
        prs = " ".join(f"#{r['pr']}" for r in seats)
        title = f"ci: lane batch {name(node)} ({prs})"
        regression = []
        for request in seats:
            for line in self.actions.body_lines(node["repo"], request["pr"], "Regression-Test:"):
                if line not in regression:
                    regression.append(line)
        body = "\n".join([
            f"ci-fleet lane batch {name(node)}: a test run, never merged. ci-fleet closes it when the run settles.",
            "",
            f"Base: main at {node['base']}",
            "Members (each head merged in, in order):",
            *[f"- #{r['pr']} at {r['head']}" for r in seats],
            "",
            "A green run posts `main fast lane / Main promotion gate (batch)` on each member head; land verifies it.",
            "",
            "Changelog: none — a ci-fleet lane batch test run, closed unmerged",
            *regression,
        ])
        return title, body

    # -- an in-flight node --------------------------------------------------------------
    def _advance(self, node: dict, by_key: dict, now: int, confirm_closed, verified_heads) -> None:
        members = self.members(node)
        seats = [r for r in members if r["state"] == "boarded"]
        if not node.get("verified_green_run_id"):
            # A pre-upgrade node may already have published a receipt before its other seats settled.
            receipt_seat = next((r for r in members if r.get("batch_pass") == node["id"] and r.get("run_id")), None)
            if receipt_seat:
                node = self._set(node, verified_green_run_id=receipt_seat["run_id"],
                                 run_id=receipt_seat["run_id"], run_index=receipt_seat["run_index"])
        if node.get("verified_green_run_id"):
            self._green(node, seats, by_key, now, verified_heads)
            return
        if not seats:
            self._retire(node, now, "empty", "every seat went stale, left or closed")
            return
        pull = by_key.get((node["repo"], node["pr"]))
        if pull is None and confirm_closed and not confirm_closed(node["repo"], node["pr"]):
            return  # missing from the list but still open: no evidence
        pseudo = {"state": "running" if node["run_id"] else "requested", "head": node["head"],
                  "run_floor": node["run_floor"], "requested_at": node["labelled"] or node["departed"],
                  "run_id": node["run_id"]}
        change = lane_mod.observe(pseudo, pull, self.lane.config, now, self.lane.settings()["no_run_minutes"] * 60,
                                  batch=True)
        if change is None:
            return
        state = change["state"]
        if change.get("run_id"):
            node = self._set(node, run_id=change["run_id"], run_index=change.get("run_index"))
        if state == "passed":
            # plurx's land checks the run itself concluded success: wait for that, never post early.
            run = next((r for r in (pull or {}).get("runs") or [] if r.get("id") == node["run_id"]), None)
            status = (run or {}).get("status")
            if status != "success":
                if not node.get("gate_green_at"):
                    node = self._set(node, gate_green_at=change.get("finished_at") or now)
                gate_done = node["gate_green_at"]
                if status in ("failure",):
                    state = "failed"
                elif status in ("cancelled", "skipped"):
                    state, change = "lost", dict(change, reason="the run ended without success after a green gate")
                elif now - gate_done >= self.lane.settings()["no_run_minutes"] * 60:
                    state, change = "lost", dict(change, reason="the run never concluded after its gate went green")
                else:
                    return
        if state == "running":
            return
        if state == "passed":
            node = self._set(node, verified_green_run_id=node["run_id"])
            self._green(node, seats, by_key, now, verified_heads)
        elif state == "failed":
            self._red(node, seats, change.get("failed_jobs") or [], by_key, now)
        elif state == "lost" and node["redispatches"] < self.lane.settings()["redispatches"]:
            try:  # restart the run it gave up on (adopting it would match the same run again)
                floor = self.actions.label(node["repo"], node["pr"], node["head"], adopt=False)
            except lane_mod.HeadNotReady as error:
                self._not_ready(node, now, error.reason, by_key)
                return
            self._set(node, run_floor=floor, run_id=None, run_index=None, labelled=now, gate_green_at=None,
                      deferred_at=None, redispatches=node["redispatches"] + 1,
                      reason="re-dispatched: " + change.get("reason", ""))
            self._event(now, "redispatched", node, reason=change.get("reason"))
        else:
            self.dissolve(node["root"], now, f"{name(node)} {state}: {change.get('reason', '')}", by_key=by_key)

    def _not_ready(self, node: dict, now: int, reason: str, by_key: dict) -> None:
        """The forge has not processed the batch PR's head: ask again next poll, or give up after no_run_minutes."""
        since = node.get("deferred_at") or now
        if now - since >= self.lane.settings()["no_run_minutes"] * 60:
            self.dissolve(node["root"], now, f"{name(node)} could not be labelled for {(now - since) // 60} min: {reason}",
                          by_key=by_key)
            return
        if node.get("deferred_at") is None or node.get("reason") != reason:
            self._set(node, deferred_at=since, reason=reason)

    def _green(self, node: dict, seats: list[dict], by_key: dict, now: int, verified_heads) -> None:
        url = self.actions.run_url(node["repo"], node["run_index"] or node["run_id"])
        everyone = [r["pr"] for r in self.members(node)]
        for request in seats:  # a failure part way is retried: posted seats are no longer boarded
            key = (request["repo"], request["pr"])
            head = verified_heads.get(key, (by_key.get(key) or {}).get("head_sha"))
            if head != request["head"]:
                continue  # a later observation can settle this seat
            self.actions.status(node["repo"], request["head"], receipt(node, [p for p in everyone if p != request["pr"]]), url)
            # No started_at: a batch's wall time is not one PR's lane time (lane_p50 reads solo runs only).
            self._seat(request, now, state="passed", run_id=node["run_id"], run_index=node["run_index"],
                       finished_at=now, batch_pass=node["id"],
                       reason=f"batch {name(node)} green in run {node['run_index'] or node['run_id']}: "
                              "the batch receipt is on this head")
            self.store.event(now, "passed", request=request, payload={"batch": node["root"], "label": node["label"],
                                                                      "run_id": node["run_id"]})
            self.store.event(now, "receipt_issued", request=request, payload={"batch": node["root"], "pr": node["pr"]})
        if any(r["state"] == "boarded" for r in self.members(node)):
            return
        node = self._retire(node, now, "green", "run green: receipts posted")
        parent, sibling = self.node(node["parent"]), self._sibling(node)
        if parent and parent["state"] == "red" and sibling and sibling["state"] == "green":
            self._event(now, "interaction", parent, prs=[r["pr"] for r in self.members(parent)],
                        meaning="the batch was red but both halves are green: its members broke each other")

    def _red(self, node: dict, seats: list[dict], failed: list[str], by_key: dict, now: int) -> None:
        node = self._retire(node, now, "red", "run red: " + (", ".join(failed) if failed else "see the run"),
                            failed_jobs=failed)
        sibling = self._sibling(node)
        parent = self.node(node["parent"])
        if parent and parent["label"] == "root" and sibling and sibling["state"] == "red" \
                and set(failed) & set(sibling["failed_jobs"] or []):
            jobs = sorted(set(failed) & set(sibling["failed_jobs"] or []))
            self.store.set_config("batch_suspect", {"at": now, "batch": node["root"], "jobs": jobs})
            self._event(now, "suspect_main", node, jobs=jobs)
            self.dissolve(node["root"], now, "suspect main: both halves fail " + ", ".join(jobs), by_key=by_key)
            return
        self._split(node, seats, by_key, now)

    def _eliminate(self, node: dict, by_key: dict, now: int) -> None:
        node = self._set(node, state="eliminated", settled=now, closed=1, reason="red by elimination: not run, split directly")
        self._event(now, "split", node, eliminated=True)
        self._split(node, [r for r in self.members(node) if r["state"] == "boarded"], by_key, now)

    def _split(self, node: dict, seats: list[dict], by_key: dict, now: int) -> None:
        """Halve a red (or red-by-elimination) node. A half of one PR is that PR's own solo run.

        Both halves are recorded before any forge call, so a failure leaves pending
        nodes the next poll dispatches (or seats the stranded sweep sends solo).
        """
        if not seats:
            return
        half = len(seats) // 2
        groups = [g for g in (seats[:half], seats[half:]) if g]
        self._event(now, "split", node, halves=[[r["pr"] for r in g] for g in groups])
        prefix = "" if node["label"] == "root" else node["label"]
        # In turn (borrow_slots off) only when both halves are batches: a green first half
        # then makes the second red by elimination. Single-PR halves run alone at once.
        in_turn = not self.lane.settings()["borrow_slots"] and len(groups) == 2 and all(len(g) > 1 for g in groups)
        children, first = [], None
        for side, group in zip("AB", groups):
            if len(group) == 1:
                continue
            child = self._insert({"root": node["root"], "parent": node["id"], "label": prefix + side, "repo": node["repo"],
                                  "members": [r["id"] for r in group], "state": "pending", "created": now,
                                  "wait_for": first["id"] if in_turn and first else None})
            first = first or child
            children.append(child)
        for group in groups:
            if len(group) == 1:
                self._guard(self._solo, group[0], by_key.get((group[0]["repo"], group[0]["pr"])), now,
                            f"the single PR left from red batch {name(node)}: verifying it alone")
        for child in children:
            self._guard(self._resolve, child, by_key, now)

    def _sibling(self, node: dict) -> dict | None:
        if not node["parent"]:
            return None
        return next((n for n in self.nodes(root=node["root"]) if n["parent"] == node["parent"] and n["id"] != node["id"]), None)

    def _retire(self, node: dict, now: int, state: str, reason: str, **extra) -> dict:
        """Settle a node first, then stop its run and close its PR (best effort; the close sweep retries)."""
        node = self._set(node, state=state, settled=now, reason=reason, **extra)
        self._event(now, "run_green" if state == "green" else "run_red" if state == "red" else "settled", node,
                    state=state, reason=reason)
        if state in ("empty", "dissolved") and node.get("run_id"):
            self._guard(self.actions.cancel, node["repo"], node["run_id"])
        if node.get("pr"):
            self._guard(self._close, node)
        return self.node(node["id"])

    def _close(self, node: dict) -> None:
        self.actions.close(node["repo"], node.get("pr"), node.get("branch"))
        self._set(node, closed=1)

    # -- solo, and dissolving ----------------------------------------------------------
    def _solo(self, request: dict, pull: dict | None, now: int, reason: str) -> None:
        """Run the request's own head on its own: the ordinary requested lane, labelled by ci-fleet."""
        if pull is None or pull.get("head_sha") != request["head"]:
            return  # closed or moved: its own observation settles it
        left = tuple(row["run_id"] for row in self.store.rows(
            "SELECT run_id FROM lane_requests WHERE repo=? AND pr=? AND head=? AND state='left' AND run_id IS NOT NULL",
            (request["repo"], request["pr"], request["head"])))
        try:
            floor = self.actions.label(request["repo"], request["pr"], request["head"], exclude=left)
        except lane_mod.HeadNotReady as error:
            # Nothing labelled. The seat stays queued or boarded (with no live node: the stranded
            # sweep), so the next poll asks again; whatever called this carries on without it.
            # One the forge leaves unprocessed for no_run_minutes goes lost, as a label with no run would.
            since = request.get("deferred_at") or now
            self.lane._deferred(now, request["repo"], request["pr"], request["head"], "ci-fleet",
                                request.get("session"), error.reason)
            if now - since >= self.lane.settings()["no_run_minutes"] * 60:
                self._seat(request, now, state="lost", deferred_at=None,
                           reason=f"not labelled: waited {(now - since) // 60} min for the forge. {error.reason}")
                self.store.event(now, "lost", request=request, payload={"reason": "head never ready", "batch": request.get("batch_id")})
            elif request.get("reason") != error.reason or request.get("deferred_at") is None:
                self._seat(request, now, reason=error.reason, deferred_at=since)
            return
        self._seat(request, now, state="requested", run_floor=floor, run_id=None, labelled_at=now, deferred_at=None,
                   reason=reason)
        self.store.event(now, "solo", request=request, payload={"reason": reason, "batch": request.get("batch_id")})

    def dissolve(self, root: int, now: int, reason: str, *, actor: str | None = None, by_key: dict | None = None) -> int:
        """Stop a batch tree: cancel its runs, close its PRs, and run every seat still boarded solo."""
        nodes = self.nodes(root=root)
        if not nodes:
            raise lane_mod.LaneError(404, f"there is no batch b-{root}")
        for node in nodes:
            if node["state"] == "running":
                self._retire(node, now, "dissolved", reason)
            elif node["state"] == "pending":  # a branch pushed or a PR opened before it stopped is cleaned up
                self._set(node, state="dissolved", settled=now,
                          closed=0 if node.get("pr") or node.get("branch") else 1, reason=reason)
        seats = [lane_mod._decode(r) for r in self.store.rows(
            "SELECT * FROM lane_requests WHERE state='boarded' AND batch_id=?", (root,))]
        for request in seats:  # any that fails stays boarded with no live node: the stranded sweep retries it
            pull = (by_key or {}).get((request["repo"], request["pr"])) or {"head_sha": request["head"]}
            self._guard(self._solo, request, pull, now, f"batch b-{root} dissolved ({reason}): running solo")
        self.store.event(now, "dissolved", actor=actor, payload={"batch": root, "reason": reason[:300],
                                                                  "prs": [r["pr"] for r in seats]})
        return len(seats)

    def dissolve_all(self, now: int, actor: str, by_key: dict | None = None) -> int:
        roots = sorted({n["root"] for n in self.in_flight()} | {r["batch_id"] for r in self._stranded()})
        if not roots:
            raise lane_mod.LaneError(409, "no batch is in flight")
        return sum(self.dissolve(root, now, f"dissolved by {actor}", actor=actor, by_key=by_key) for root in roots)

    # -- read models ---------------------------------------------------------------------
    def tree(self, root: int) -> dict:
        nodes = sorted(self.nodes(root=root), key=lambda n: n["id"])
        by_parent: dict = {}
        for node in nodes:
            by_parent.setdefault(node["parent"], []).append(node)

        def build(node):
            seats = self.members(node)
            return {"id": node["id"], "label": node["label"], "state": node["state"], "pr": node["pr"],
                    "run_id": node["run_id"], "run_index": node["run_index"], "head": node["head"],
                    "base": node["base"], "departed": node["departed"], "settled": node["settled"],
                    "reason": node["reason"], "failed_jobs": node["failed_jobs"] or [],
                    "run": node["state"] != "eliminated", "red": node["state"] in ("red", "eliminated"),
                    "prs": [r["pr"] for r in seats], "seats": [{"pr": r["pr"], "head": r["head"], "state": r["state"],
                                                                "session": r["session"], "attempt": r["attempt"]}
                                                               for r in seats],
                    "children": [build(child) for child in by_parent.get(node["id"], [])]}

        root_node = next((n for n in nodes if n["id"] == root), None)
        return build(root_node) if root_node else {}

    def recent(self, limit: int = 20) -> list[dict]:
        roots = self.store.rows("SELECT id FROM lane_batches WHERE parent IS NULL ORDER BY id DESC LIMIT ?", (limit,))
        return [self.tree(r["id"]) for r in roots]

    def counts(self, since: int) -> dict:
        rows = self.store.rows("SELECT state, parent IS NULL AS root, COUNT(*) AS n FROM lane_batches "
                               "WHERE created>=? GROUP BY state, root", (since,))
        out = {"roots": 0, "runs": 0, "in_flight": len(self.in_flight())}
        for row in rows:
            out["roots"] += row["n"] if row["root"] and row["state"] != "empty" else 0
            out["runs"] += row["n"] if row["state"] in ("green", "red", "running", "dissolved") else 0
            out[row["state"]] = out.get(row["state"], 0) + row["n"]
        return out


def _decode(row: dict | None) -> dict | None:
    if row:
        for key in ("members", "failed_jobs"):
            if isinstance(row.get(key), str):
                try:
                    row[key] = json.loads(row[key])
                except ValueError:
                    row[key] = []
    return row
