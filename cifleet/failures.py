"""Why a job failed, read from its log.

A failed job is one of four things, and only one of them is the fleet's fault:

* ``runner``  the runner or its host could not run the job (disk, memory bounds,
              OOM, network, image, filesystem);
* ``change``  the change under test failed (compile, test, policy, paperwork);
* ``echo``    the job only reports that another job in the run failed;
* ``unknown`` the log names no cause this table knows.

The forge records none of this, so a runner that fails every job it takes looks,
from the queue, like a run of unlucky pull requests. This module names the cause
from the log and nothing else: it is pure, and the collector owns fetching the log
and remembering the answer.

The table is ordered. A log that matches several rows is the first one, so the
rows that a later failure can only be a consequence of come first: a job stopped
by a full disk may also print a compiler error, and it is the disk that failed it.
``unknown`` is a result, not a default to hide behind: the console lists those
logs so a new cause gets a row here instead of staying invisible.
"""

from __future__ import annotations

import re

RUNNER, CHANGE, ECHO, UNKNOWN = "runner", "change", "echo", "unknown"
SIDES = (RUNNER, CHANGE, ECHO, UNKNOWN)
LOG_GONE = "log_gone"
# Not read from a log: the overflow scaler's own record that AWS reclaimed the spot VM a task
# was running on (cifleet/overflow_view.py). The collector names it where the log names
# nothing of its own, which is how such a job ends: killed from outside, or cut short.
SPOT = "spot_interruption"
# Read from what a log lacks, not from a line in it: act closes every job it ends, whatever ended
# it, with "Job failed". A log that just stops means the runner stopped reporting (it, its VM or
# its host died, or lost the forge), and the forge failed the task later on its own.
SILENT = "runner_silent"
NO_CAUSE_IN_LOG = ("terminated", "unclassified", LOG_GONE, SILENT)
LINE_CHARS = 240

# (cause, side, title, pattern). Each pattern was taken from a real failed job on the
# lab forge between 2026-11-21 and 2026-12-02; tests/test_failures.py holds the lines.
# Patterns are searched only in the deciding region (see `_region`), and none may scan
# without a bound: a count is anchored so a long run of digits is read once.
# A line start is (?<![^\n]), not (?:^|\n): a match that begins on the newline would show the
# operator the line before the deciding one.
CAUSES: tuple[tuple[str, str, str, str], ...] = (
    ("disk_floor", RUNNER, "Runner below the job's free-disk floor", r"is out of disk: \d{1,6}G available"),
    # The errno sentence as libc, Python and the JVM print it ("No space ...") and as Go and Node
    # print it after the failed call ("mkdir /x: no space ...", "ENOSPC: no space ..."). A bare
    # ENOSPC is not enough: a failing test that dumps a Makefile naming ENOSPC is not a full disk.
    ("disk_full", RUNNER, "Runner disk full", r"(?:No|: no) space left on device"),
    ("cache_reserve", RUNNER, "Runner cache still over budget or below its free-space reserve",
     r"(?m:^)(?:\d{4}-\d\d-\d\dT[\d:.]{8,24}Z )?ci-cache-prune: cache remains over budget or filesystem remains below reserve(?m:\r?$)"),
    ("memory_bound", RUNNER, "Runner memory bound differs from the job's requirement",
     r"Unexpected effective memory\.(?:swap\.)?max|--memory \d{1,20} option found in the workflow cannot be greater"),
    ("oom_kill", RUNNER, "Process killed for memory", r"\bKilled {2,}|exitcode '137'|signal: 9, SIGKILL"
     # sccache keeps the signal to itself and gives cargo an exit status.
     r"|(?<![^\n])(?:\S{1,40}Z )?sccache: Compile terminated by signal 9\b"),
    ("fs_readonly", RUNNER, "Runner filesystem read-only",
     r"EROFS: read-only file system"
     r"|(?<![^\n])(?:\S{1,40}Z )?mkdir /[^\n:]{1,300}/_work/[^\n:]{1,300}: read-only file system"),
    # The job's own error annotation, at the start of its line: a failing contract test prints the whole
    # workflow, with this sentence inside it.
    ("workspace_owner", RUNNER, "Runner workspace owned by root",
     r"(?<![^\n])(?:\S{1,40}Z )?::error::No non-root mounted workspace owner"),
    ("image_missing", RUNNER, "Runner could not create the job container",
     r"failed to create container: [^\n]{0,300}No such image"),
    # The registry answered, and refused: the runner's network path may not pull this image.
    ("image_pull", RUNNER, "Runner was refused the job's image",
     r"failed to resolve reference \"[^\"\n]{1,300}\": failed to do request: [^\n]{0,300}: Forbidden"),
    ("registry_read", RUNNER, "Runner's pull of the job image broke off",
     r"(?<![^\n])(?:\S{1,40}Z )?Error response from daemon: (?:failed to copy: httpReadSeeker: failed open"
     r"|failed to resolve reference \"[^\"\n]{1,300}\"): failed to (?:do request|authorize): "
     r"[^\n]{0,400}(?:: EOF|connection reset by peer)"),
    ("forge_closed", RUNNER, "Forge closed the task while the job was running",
     r"(?<![^\n])(?:\S{1,40}Z )?::error::Error runner api getting task: task is not running"),
    # Both lines came from jobs without a container, which run with the tools their runner's
    # host has. A container job whose image lacks the tool prints the same line: the log
    # cannot tell the two apart, so the row names only what it saw.
    ("tool_missing", RUNNER, "A tool the job runs is not installed where it ran",
     r"Cannot find: node in PATH|: (?:readelf|make): command not found"),
    # Docker's own client saying the daemon socket is absent. Jobs on the general labels drive
    # buildx through it, so a runner that runs them without the socket fails each one. A job
    # that asks for Docker on a label that never promised it prints the same lines; the row
    # keeps the client's full sentence so that a test merely naming the error does not match.
    ("docker_missing", RUNNER, "No Docker daemon where the job ran",
     r"Cannot connect to the Docker daemon at unix://[^\s]{1,200}\. Is the docker daemon running\?"
     r"|failed to connect to the docker API at unix://[^\s]{1,200}; check if the path is correct and if the daemon is running"),
    ("cache_owner", RUNNER, "Runner tool cache could not be prepared for the job",
     r"ci-cargo-cache-prepare: cannot resolve cache component"
     r"|failed to open `/opt/forgejo-[^/`\n]{1,100}/tool-cache/[^`\n]{1,400}`(?:\n[^\n]{0,80}){1,3}Permission denied \(os error 13\)"
     # rustc's own error line refused a source in that cache, or rm was refused there and that
     # ended the step. An
     # rm refusal the step survived decides nothing: what failed later does.
     r"|(?<![^\n])(?:\S{1,40}Z )?(?:\x1b\[\d{1,3}m){0,3}error(?:\x1b\[\d{1,3}m){0,3}: couldn't read "
     r"`/opt/forgejo-[^/`\n]{1,100}/tool-cache/[^`\n]{1,400}`: Permission denied \(os error 13\)"
     r"|(?<![^\n])(?:\S{1,40}Z )?rm: cannot remove '/opt/forgejo-[^/'\n]{1,100}/tool-cache/[^'\n]{1,400}': "
     r"Permission denied\n(?:\S{1,40}Z )?⚙️ \[runner\]: (?:RUN exit status|exitcode ')"),
    ("action_cache_lock", RUNNER, "Runner's action cache is locked by an earlier git",
     r"(?<![^\n])(?:\S{1,40}Z )?⚙️ \[runner\]: could not fetch remote 'origin': fatal: Unable to create '/[^'\n]{1,400}/shallow\.lock': File exists"),
    ("action_checkout_write", RUNNER, "Runner could not write out an action's files",
     r"(?<![^\n])(?:\S{1,40}Z )?⚙️ \[runner\]: git worktree add error: Preparing worktree "
     r"\(detached HEAD [0-9a-f]{7,64}\)(?:\\n|\n)error: unable to write file "),
    # The buildx builder container the runner starts never brought its buildkitd socket up
    #. buildx prints this while booting it. The
    # pattern does not require the boot context: a job's own build whose buildkitd died would match too.
    ("buildkit_boot", RUNNER, "Runner's buildx builder did not start",
     r"error: failed to list workers: Unavailable: connection error: desc = \"transport: Error while dialing: "
     r"dial unix /run/buildkit/buildkitd\.sock: connect: no such file or directory\""
     r"|error: failed to list workers: Unavailable: connection error: desc = \"error reading server preface: "
     r"[^\"\n]{0,80}/run/buildkit/buildkitd\.sock: use of closed network connection\""),
    ("egress", RUNNER, "Runner could not reach a host the job needs",
     r"CONNECT tunnel failed|Resolving timed out after|could not download file from|Unable to make request: ECONNRESET"
     r"|\"git\": executable file not found"
     # act's own fetch of a `uses:` action: a broken TLS handshake, a 502 and a 503 (2026-12-18 to 12-22).
     # Only those: a host that does not resolve, or a 404, can be the change's own typo in `uses:`.
     r"|(?<![^\n])(?:\S{1,40}Z )?⚙️ \[runner\]: (?:could not fetch remote 'origin'|unable to probe object format for [^\n]{1,300}?)"
     r": fatal: unable to access 'https://[^'\n]{1,300}': (?:gnutls_handshake\(\) failed|The requested URL returned error: 5\d\d)"
     # The same fetch when the host's 5xx reaches git after the handshake.
     r"|(?<![^\n])(?:\S{1,40}Z )?⚙️ \[runner\]: unable to probe object format for https://[^\s:]{1,300}: ls-remote failed "
     r"https://[^\s:]{1,300}: error: RPC failed; HTTP 5\d\d "
     r"|(?<![^\n])(?:\S{1,40}Z )?⚙️ \[runner\]: could not fetch remote 'origin': error: RPC failed; HTTP 5\d\d "
     r"|(?<![^\n])(?:\S{1,40}Z )?E: Failed to fetch [^\n]{1,300} 403  Forbidden \[IP: 127\.0\.0\.1 3128\]"
     r"(?:\n(?:\S{1,40}Z )?[EWN]: [^\n]{0,400}){0,24}\n(?:\S{1,40}Z )?⚙️ \[runner\]: (?:RUN exit status|exitcode ')"),
    ("artifact_store", RUNNER, "Artifact store read failed",
     r"Failed to ListArtifacts|Artifact download failed after"),
    ("signing_identity", RUNNER, "Signing identity missing on the runner", r"exportArchive No signing certificate"),
    # Xcode could not read its account credentials from the runner user's keychain because nobody
    # was there to allow it (errSecInteractionNotAllowed, which a locked keychain gives a job with no
    # user session), and then refused to sign for want of an account (gha-macb-mobile-signing-01,
    # 2026-12-21 to 12-26). Both halves are needed: Xcode prints the first in an archive that fails
    # for another reason too (9 Swift compile failures, 2026-12-24 to 12-26). The publisher prints
    # the whole result on one line, so one line holds both. Its own row: installing a certificate
    # does not cure it.
    ("keychain_access", RUNNER, "Runner's keychain refused access with nobody there to allow it",
     # Xcode's own account-manager line, so that a test quoting the bare error code is not this.
     r"DVTDeveloperAccountManager: Failed to load credentials for [^\n:]{1,80}: "
     r"Error Domain=DVTDeveloperAccountCredentialsError Code=0 [^\n]{1,600}?Error Domain=DVTSecErrorDomain Code=-25308 "
     r"[^\n]{0,16384}?error: (?:exportArchive )?No Accounts"),
    ("emulator_boot", RUNNER, "Emulator did not boot", r"Timeout waiting for emulator to boot"),
    # plurx's preflight gives its model checker 60 s of wall clock. All 10 of these since 2026-12-24
    # whose host is known ran on one busy host (host4, 10 of its 43 preflights; none of 413 elsewhere), so
    # the change is rarely what failed; but the log does not name the host, so the side stays unknown.
    # Only as the last thing the step said: read before the rows below, whose words the preflight's own
    # passing tests print.
    ("model_check_timeout", UNKNOWN, "Model check ran out of time",
     r"\{\"config\": \"[^\"\n]{1,80}\", \"reason\": \"TLC timed out\"[^\n]{0,600}\n"
     r"(?:\S{1,40}Z )?⚙️ \[runner\]: (?:RUN exit status|exitcode ')"),
    # The preflight's own verdicts, read like the row above. Until 2026-12-27 it printed neither: its
    # formal mapping step ended at `catalog ok` and its unit runner at an encoded journal. A class whose
    # fixture broke is named one line before the refusal it leads to.
    ("python_units", CHANGE, "The preflight's Python tests failed",
     r"(?<![^\n])(?:\S{1,40}Z )?Python units failed: \d{1,9}: [^\n]{1,4096}\n"
     r"(?:(?:\S{1,40}Z )?(?:Main )?Python receipt refus(?:ed|al): [^\n]{0,400}\n)?"
     r"(?:\S{1,40}Z )?⚙️ \[runner\]: (?:RUN exit status|exitcode ')"),
    ("formal_mapping", CHANGE, "A formal model's mapped source changed and needs its review",
     r"(?<![^\n])(?:\S{1,40}Z )?check-formal: [\w-]{1,80} mapping refused: [^\n]{1,4096}\n"
     r"(?:\S{1,40}Z )?⚙️ \[runner\]: (?:RUN exit status|exitcode ')"),
    ("policy", CHANGE, "Policy, paperwork or receipt refusal",
     r"[Pp]aperwork failed|receipt refus|ReceiptError|history audit error|Regression-Test line"
     r"|needs a tests/client-fixes\.toml anchor row|fmt-check\] Error|qualification receipt failed"),
    ("new_test_failure", CHANGE, "Tests fail on the change and pass at the merge base", r"NEW failure \("),
    ("environment_sensitive", UNKNOWN, "A test failed on its shard and passes alone at both commits",
     r"(?<![^\n])(?:\S{1,40}Z )?- ENVIRONMENT-SENSITIVE failure \("),
    ("ui_baseline", CHANGE, "Rendered UI differs from the committed baseline",
     r"If this change is intended: scripts/ui-baseline"),
    # Cargo was told --locked and the committed lock no longer satisfies its manifest.
    ("lock_stale", CHANGE, "A committed Cargo.lock does not match its manifest",
     r"cannot update the lock file [^\n]{1,300} because --locked was passed"),
    ("compiler_crash", UNKNOWN, "The compiler crashed",
     # BuildKit prefixes the diagnostic with the step and elapsed seconds.
     r"(?<![^\n])(?:\S{1,40}Z )?(?:#\d{1,6} \d{1,9}\.\d{1,6} )?error: rustc interrupted by SIG(?:SEGV|BUS|ILL)\b"
     r"|(?<![^\n])(?:\S{1,40}Z )? {0,8}process didn't exit successfully: `[^\s`]{1,300}/bin/(?:rustc|clippy-driver) "
     r"[^\n]{1,32768} \(signal: (?:4, SIGILL|(?:7|10), SIGBUS|11, SIGSEGV)"
     r"|(?<![^\n])(?:\S{1,40}Z )?sccache: Compile terminated by signal (?:4|7|10|11)\b"
     r"|(?<![^\n])(?:\S{1,40}Z )?rustc-LLVM ERROR: Cannot select: "),
    # Gradle's final verdicts. A FAILED task alone can be a runner fault.
    ("gradle_check", CHANGE, "Gradle reported lint errors or failing tests",
     r"(?<![^\n])(?:\S{1,40}Z )?> (?:Lint found errors in the project; aborting build\."
     r"|There were failing tests\. See the report at: file://)"),
    # AndroidJUnitRunner's final count, after the individual failures.
    ("android_instrumentation", CHANGE, "Android instrumentation tests failed",
     r"(?<![^\n])(?:\d{4}-\d\d-\d\dT[\d:.]{8,24}Z )?Tests run: \d{1,9},  Failures: [1-9]\d{0,8}(?![^\n])"),
    ("test_or_compile", CHANGE, "Compile or test failure",
     r"could not compile|test failed, to rerun|test result: FAILED|FAILED captures|(?<!\d)\d{1,9} failed ·"
     r"|compilation failed|error\[E\d{4}\]|AssertionError|error: cannot find|web-types: FAIL|TLC timed out"
     r"|\*\* TEST EXECUTE FAILED \*\*"
     # An Xcode archive whose failed command is the Swift compiler, as the mobile publisher prints it:
     # one line, xcodebuild's newlines and tabs escaped.
     r"|\*\* ARCHIVE FAILED \*\*[^\n]{0,200}?The following build commands failed:(?:\\[nt]|[\s\",]){0,20}SwiftCompile "
     # plurx's browser playback lab, which prints no test runner's summary.
     # It names this outcome only when a case failed; a clean run says `outcome passed`.
     r"|(?<![^\n])(?:\S{1,40}Z )?RESULT  \d{1,4}/\d{1,4} passed · outcome browser_playback"),
    ("test_count", CHANGE, "Tests passed but not the number the contract names",
     r"expected \d{1,9} matching Rust test\(s\), but \d{1,9} passed"),
    # The store answered that the run holds no such artifact: the job that makes it did not
    # upload one. That job's own row carries the cause.
    ("artifact_missing", ECHO, "Needs an artifact another job did not upload",
     r"Unable to download artifact\(s\): Artifact not found"),
    ("upstream", ECHO, "Reports another job's failure",
     r"ended with: failure|Store verdict:|new Rust unit failures \(see the merge-base|selection did not complete"
     r"|a shard could not run its partition|(?:Selected Rust units|Required preflight) did not pass: failure"
     r"|incomplete: shard receipts \[|baseline failures cannot authorize promotion"
     # The Store union check, naming the shard job whose test failed.
     r"|Store shard failed: Store shard \d{1,4} did not pass assigned test "
     # Missing Store receipts and the instrumented gate repeat earlier failures
     #. The jobs that ran the tests carry the cause.
     r"|(?<![^\n])(?:\d{4}-\d\d-\d\dT[\d:.]{8,24}Z )?(?:Store shard failed: expected \d{1,4} receipts; found \d{1,4}"
     r"|The complete instrumented Rust qualification did not pass\.)(?![^\n])"
     # The unit graph's last job, repeating the verdict job before it.
     r"|(?<![^\n])(?:\S{1,40}Z )?the verdict ended with failure(?![^\n])"),
    # The two below are what act itself says when it stops a job, so they are read last:
    # a step that printed its own failure is explained by that, not by how act ended it.
    # A job that reaches timeout-minutes. Whether the runner was slow or the job hung is not
    # in the log, so the side stays unknown.
    ("timed_out", UNKNOWN, "Job ran until its timeout", r"\[runner\]: context deadline exceeded"),
    # Cancelled from outside the job: the run was cancelled (a sibling failed, the head moved)
    # or the runner went away. The log cannot tell which.
    ("terminated", UNKNOWN, "Job cancelled or killed from outside",
     r"\[runner\]: context canceled|this step has been cancelled|exitcode '143'"
     r"|git worktree add error: [^\n]{0,300}signal: terminated"),
)
TITLES = {cause: title for cause, _, title, _ in CAUSES} | {
    "unclassified": "No known cause in the log", LOG_GONE: "The forge has no log for this job",
    SPOT: "AWS reclaimed the spot VM the job was running on",
    SILENT: "Log stops: the runner never reported the job's end"}
SIDE_OF = {cause: side for cause, side, _, _ in CAUSES} | {"unclassified": UNKNOWN, LOG_GONE: UNKNOWN,
                                                        SPOT: RUNNER, SILENT: RUNNER}
_COMPILED = tuple((cause, side, re.compile(pattern)) for cause, side, _, pattern in CAUSES)
_STEP = "⭐ Run "
_STEP_KIND = re.compile(r"(?:Main |Pre |Post )?([^\n]*)")
# The line on which act ends the job. A step with continue-on-error prints
# "[runner]: Failed to execute step (but continue-on-error is true): ..." instead, which
# this does not match: that step did not fail the job.
_FATAL = re.compile(r"⚙️ \[runner\]: (?:exitcode '\d{1,5}': failure|RUN exit status|context canceled"
                    r"|context deadline exceeded|this step has been cancelled)|❌  Failure - ")
# What the runner writes first and act writes last, in any log of a job that ran to an end.
_RECEIVED = " received task "
_CLOSED = "🏁  Job "
_CLOSING_BYTES = 8 << 10
# A last line that says something went wrong is a reason nobody has given a row yet, not a silence.
# A word start, so that cargo naming the crate `thiserror` is not one; `ReceiptError` is.
_COMPLAINT = re.compile(r"(?i:(?<![a-z])(?:error|cannot|could not|fail|denied|refused|not found|no such|unable|invalid"
                        r"|forbidden|fatal|panic|killed|segmentation))|[a-z]Error\b")
# Rows about what the runner does before the job's first step.
_BEFORE_STEPS = frozenset({"registry_read"})
_ENDS_ITS_STEP = frozenset({"policy"})
_UNIT_RUNNER = re.compile(r"(?:validation|operations): discovered=\d{1,9}, historical-passes=\d{1,9}, pending=\d")
_STOPS = frozenset({"timed_out", "terminated"})
_EXITED = re.compile(r"⚙️ \[runner\]: (?:exitcode '(?!143')\d{1,5}': failure|RUN exit status)|❌  Failure - ")
_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
STEP_BYTES = 2 << 20  # of the failing step's output, counted back from the line that ended the job
TAIL_BYTES = 64 << 10  # of a log in which act never names a failing step


def _region(log: str) -> tuple[int, int]:
    """[start, end) of the text that decides the cause.

    That is the output of the step that ended the job, up to and including act's
    line saying so. Text before it came from steps that succeeded or were allowed to
    fail: a retried download or a test that prints ENOSPC on purpose must not turn a
    compile error into a runner fault. A log in which act names no failing step (the
    container could not be created, the runner refused the job) is decided by its end.
    """
    fatal = _FATAL.search(log)
    if not fatal:
        return max(0, len(log) - TAIL_BYTES), len(log)
    end = log.find("\n", fatal.start())
    end = len(log) if end < 0 else end
    floor = max(0, fatal.start() - STEP_BYTES)
    start = log.rfind(_STEP, floor, fatal.start())
    return (floor if start < 0 else start), end


def _silent(log: str) -> bool:
    """Whether the runner took the job and its log then just stops."""
    last = log[-_CLOSING_BYTES:].rstrip().rpartition("\n")[2]  # act's own lines included
    return (_RECEIVED in log[:_CLOSING_BYTES] and _CLOSED not in log[-_CLOSING_BYTES:]
            and not _FATAL.search(log) and not _COMPLAINT.search(last))


def classify(log: str, *, cut: bool = False) -> dict:
    """{'cause', 'side', 'step', 'line'} for one job log.

    ``cut`` says the caller did not read the log to its end, so where it stops means nothing.

    ``step`` is the step that ended the job and ``line`` is the deciding line
    without its timestamp, both bounded: they are shown to an operator, never
    parsed again.
    """
    start, end = _region(log)
    step = _last_step(log, start, end)
    silent = not cut and _silent(log)
    stopped = silent or bool(_FATAL.search(log, start, end)) and not _EXITED.search(log, start, end)
    in_units = stopped and bool(_UNIT_RUNNER.search(log, 0, end))
    for cause, side, pattern in _COMPILED:
        if step and cause in _BEFORE_STEPS:
            continue
        if stopped and (cause in _ENDS_ITS_STEP or in_units and side != RUNNER and cause not in _STOPS):
            continue
        match = pattern.search(log, start, end)
        if match:
            line_start = log.rfind("\n", start, match.start()) + 1 or start
            line_end = log.find("\n", match.start(), end)
            line = log[max(line_start, match.start() - LINE_CHARS):end if line_end < 0 else line_end]
            # buildkit pads its lines with NULs, which would push the words out of the shown length
            return {"cause": cause, "side": side, "step": step,
                    "line": _STAMP.sub("", line).replace("\0", "").strip()[:LINE_CHARS]}
    last = _tail_line(log, start, end)
    if silent:
        return {"cause": SILENT, "side": RUNNER, "step": step, "line": last}
    return {"cause": "unclassified", "side": UNKNOWN, "step": step, "line": last}


def _last_step(log: str, start: int, end: int) -> str:
    at = log.rfind(_STEP, start, end)
    if at < 0:
        return ""
    return _STEP_KIND.match(log, at + len(_STEP), min(end, at + len(_STEP) + LINE_CHARS + 8)).group(1).strip()[:LINE_CHARS]


def _tail_line(log: str, start: int, end: int) -> str:
    """The last line of output before act's own closing lines."""
    for line in reversed(log[max(start, end - 8192):end].splitlines()):
        text = _STAMP.sub("", line).strip()
        if text and "skipping post step" not in text and not text.startswith(("🏁", "Job '", "⭐", "🐳", "✅", "⚙️", "❌")):
            return text[:LINE_CHARS]
    return ""


def summarize(rows: list[dict], *, now: int, days: int) -> dict:
    """Group ledger rows by cause for the console: counts, runners, first and last seen."""
    causes: dict[str, dict] = {}
    for row in rows:
        entry = causes.setdefault(row["cause"], {
            "cause": row["cause"], "title": TITLES.get(row["cause"], row["cause"]),
            "side": row["side"], "count": 0, "first": row["stopped"], "last": row["stopped"],
            "runners": {}, "example": None})
        entry["count"] += 1
        entry["first"] = min(entry["first"], row["stopped"])
        if row["stopped"] >= entry["last"]:
            entry["last"] = row["stopped"]
            entry["example"] = {"task_id": row["task_id"], "repo": row["repo"], "name": row["name"],
                                "runner": row["runner"], "step": row["step"], "line": row["line"]}
        runner = row["runner"] or "unknown"
        entry["runners"][runner] = entry["runners"].get(runner, 0) + 1
    order = {side: index for index, side in enumerate(SIDES)}
    listed = sorted(causes.values(), key=lambda e: (order.get(e["side"], 9), -e["count"], e["cause"]))
    for entry in listed:
        entry["runners"] = [{"runner": name, "count": count} for name, count in
                            sorted(entry["runners"].items(), key=lambda item: (-item[1], item[0]))[:8]]
    totals = {side: sum(e["count"] for e in listed if e["side"] == side) for side in SIDES}
    return {"generated": now, "days": days, "total": len(rows), "by_side": totals, "causes": listed}
