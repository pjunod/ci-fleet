"""The failure ledger names why a job failed, from its log, and never fails a poll doing it."""
import http.server
import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from cifleet import failures, overflow_view
from cifleet.collector import (FAILURE_LOG_BYTES, FAILURE_RETRY, FAILURE_SETTLE, Collector, make_handler)
from cifleet.forgejo import Forgejo, ForgejoError, LogGone
from cifleet.store import TASK_DAYS, Store

NOW = 1_795_630_000
STEP = "2026-11-25T13:52:28.4162477Z ⭐ Run Main Compile the gate\n"

MODEL_CHECK = ('{"config": "smoke.cfg", "reason": "TLC timed out", "receipt": "/workspace/example/api/target/'
               'verification/durable-jobs/20261227T083742.996691Z/receipt.json", "status": "failed"}')

# One real deciding line per cause, as the lab forge logged it 2026-11-21 to 2026-12-02.
REAL_LINES = {
    "cache_reserve": "ci-cache-prune: cache remains over budget or filesystem remains below reserve",
    "disk_floor": "::error::gha-worker2-plurx-heavy-01 is out of disk: 23G available at /workspace/example/api, need 25G",
    "disk_full": "OSError: [Errno 28] No space left on device: '/Users/githubrunner/forgejo-runner/_work/x/screenshots'",
    "memory_bound": "Unexpected effective memory.max: max (required 21474836480)",
    "oom_kill": "/var/run/act/workflow/8.sh: line 2:   554 Killed                  cargo metadata --locked",
    "fs_readonly": "::error::EROFS: read-only file system, open '/opt/forgejo-package-runner/_work/x/statecmd.txt'",
    "workspace_owner": "::error::No non-root mounted workspace owner; refusing to leave root-owned runner files",
    "image_missing": "failed to create container: Error response from daemon: No such image: 127.0.0.1:3000/example/api-ci@sha256:6a",
    "action_cache_lock": "⚙️ [runner]: could not fetch remote 'origin': fatal: Unable to create '/opt/forgejo-plurx-heavy/_work/94/"
                         "4c17efcdeb50b4e2c85fc1785eb120b7a1ba6ba7929352adae8ea80763a39e/shallow.lock': File exists.\\n\\n"
                         "Another git process seems to be running in this repository",
    "buildkit_boot": '39.14 error: failed to list workers: Unavailable: connection error: desc = "transport: Error while dialing: '
                     'dial unix /run/buildkit/buildkitd.sock: connect: no such file or directory"',
    "egress": "fatal: unable to access 'https://github.com/Swatinem/rust-cache/': CONNECT tunnel failed, response 403",
    "artifact_store": "::error::Unable to download artifact(s): Failed to ListArtifacts: Unexpected token 'N'",
    "image_pull": 'Error response from daemon: failed to resolve reference "docker.io/library/ubuntu:24.04": failed to do request: '
                  'Head "https://registry-1.docker.io/v2/library/ubuntu/manifests/24.04": Forbidden',
    "registry_read": 'Error response from daemon: failed to copy: httpReadSeeker: failed open: failed to do request: Get '
                     '"https://127.0.0.1:3000/v2/example/api-ci/manifests/sha256:6a": EOF',
    "forge_closed": "::error::Error runner api getting task: task is not running%0A",
    "tool_missing": "/opt/forgejo-plurx-heavy/_work/33d4988311d2a33f/act/workflow/8.sh: line 8: readelf: command not found",
    "docker_missing": "ERROR: failed to initialize builder builder-598637f9 (builder-598637f90): failed to connect to the docker API "
                      "at unix:///var/run/docker.sock; check if the path is correct and if the daemon is running",
    "cache_owner": "ci-cargo-cache-prepare: cannot resolve cache component: "
                   "/opt/forgejo-plurx-heavy/tool-cache/plurx-ci/cargo/workstation-forgejo-plurx-heavy-uid1001",
    "action_checkout_write": ("⚙️ [runner]: git worktree add error: Preparing worktree (detached HEAD 6323deb)\\nerror: unable to "
                              "write file dist/cache-DC26rUaF.js\\nerror: unable to write file dist/cleanup-BWEbZ6YT.js"),
    "test_count": "expected 76 matching Rust test(s), but 79 passed",
    "artifact_missing": "::error::Unable to download artifact(s): Artifact not found for name: cluster-transport-recovery-voter",
    "signing_identity": 'error: exportArchive No signing certificate "iOS Distribution" found',
    "keychain_access": ('DVTDeveloperAccountManager: Failed to load credentials for '
                        '00000000-0000-4000-8000-000000000002: Error Domain=DVTDeveloperAccountCredentialsError Code=0 '
                        '\\"Invalid credentials in keychain for 00000000-0000-4000-8000-000000000002, missing '
                        'Xcode-Username\\" UserInfo={NSLocalizedDescription=Invalid credentials in keychain for '
                        '00000000-0000-4000-8000-000000000002, missing Xcode-Username, NSUnderlyingError=0x7c1cbd8510 '
                        '{Error Domain=DVTSecErrorDomain Code=-25308 \\"User interaction is not allowed.\\" '
                        'UserInfo={NSLocalizedDescription=User interaction is not allowed.}}}\\nerror: exportArchive No '
                        'Accounts\\n  Add a new account in Accounts settings.'),
    "emulator_boot": "::error::Timeout waiting for emulator to boot.",
    "timed_out": "⚙️ [runner]: context deadline exceeded",
    "terminated": "⚙️ [runner]: context canceled",
    # With act's ending: the row reads it only there.
    "model_check_timeout": MODEL_CHECK + "\n⚙️ [runner]: exitcode '1': failure",
    "python_units": "Python units failed: 1: validation:test_x.Case.test_y\n⚙️ [runner]: exitcode '1': failure",
    "formal_mapping": ("check-formal: operation-progress mapping refused: 1 problem(s): authority source drift requires review: "
                       "crates/plurxd-admission/src/background_jobs.rs :: fn claim_library (01 candidate admission)"
                       "\n⚙️ [runner]: exitcode '1': failure"),
    "environment_sensitive": ("- ENVIRONMENT-SENSITIVE failure (`plurxd-http`, failed on its shard, passes on this machine at both "
                              "the head and the merge-base; 32.083 s at the head): `plurxd-http http::shared_source_playback::x`"),
    "policy": "Paperwork failed. Use make paperwork-fix locally, or inspect the trusted publisher status",
    "ui_baseline": "If this change is intended: scripts/ui-baseline --self-host --update, then commit the golden with it.",
    "new_test_failure": "- NEW failure (`plurxd`, passes at the merge-base): `plurxd::bin/plurxd http::tests::range`",
    "lock_stale": "error: cannot update the lock file /workspace/example/api/spikes/hiqlite-m0/Cargo.lock because --locked "
                  "was passed to prevent this",
    "android_instrumentation": "Tests run: 111,  Failures: 2",
    "gradle_check": "> There were failing tests. See the report at: file:///workspace/clients/android/app/build/reports/tests/testDebugUnitTest/index.html",
    "compiler_crash": "error: rustc interrupted by SIGSEGV, printing backtrace",
    "test_or_compile": 'error: could not compile `plurxd` (bin "plurxd" test) due to 1 previous error',
    "upstream": "The requested run's preflight ended with: failure",
}


FATAL = "⚙️ [runner]: exitcode '1': failure"
RECEIVED = "Runner 00000000-0000-4000-8000-000000000003 (version:v13.2.0) received task 86447 of job shard, triggered by event: x"


def stamped(*lines):
    return "".join(f"2026-11-25T13:52:35.3732004Z {line}\n" for line in lines)


def log_of(*lines):
    """A job whose step printed `lines` and then failed."""
    return STEP + stamped(*lines, FATAL, "⭐ Run Post Check out the candidate", "  ✅  Success - Post Check out the candidate")


class ClassifyCase(unittest.TestCase):
    def test_every_cause_in_the_table_is_recognised_from_its_real_line(self):
        self.assertEqual(set(REAL_LINES), {cause for cause, _, _, _ in failures.CAUSES})
        for cause, line in REAL_LINES.items():
            if cause in failures._BEFORE_STEPS:  # their own tests: a log with a step in it is not theirs
                continue
            with self.subTest(cause=cause):
                found = failures.classify(log_of("ci-cargo-jobs: 4 CPUs", line, "🏁  Job failed"))
                self.assertEqual((found["cause"], found["side"]), (cause, failures.SIDE_OF[cause]))
                self.assertEqual(found["step"], "Compile the gate")
                self.assertIn(line[:40], found["line"])
                self.assertNotIn("2026-11-25T", found["line"])

    def test_the_second_memory_bound_and_swap_forms_are_the_same_cause(self):
        for line in ("the --memory 7516192768 option found in the workflow cannot be greater than the --memory "
                     "4294967296 option from the runner configuration file",
                     "Unexpected effective memory.swap.max: max (required 0)"):
            self.assertEqual(failures.classify(log_of(line))["cause"], "memory_bound")

    def test_cache_prune_refusal_is_distinct_from_the_initial_disk_check(self):
        # Task 57771 passed the workspace check, then refused the cache filesystem.
        reserve = REAL_LINES["cache_reserve"]
        disk = "ci-require-disk: 38G available at /workspace/example/api (need 25G)"
        found = failures.classify(log_of(disk, reserve))
        self.assertEqual((found["cause"], found["side"], found["line"]), ("cache_reserve", failures.RUNNER, reserve))
        for line in ("example: " + reserve, "TESTZ " + reserve, reserve + " (dry run)", disk):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of(line))["cause"], "unclassified")
        self.assertEqual(failures.classify(log_of(REAL_LINES["disk_full"], reserve))["cause"], "disk_full")

    def test_more_real_forms_of_a_cause_read_as_that_cause(self):
        for cause, line in (
                ("tool_missing", "/opt/forgejo-plurx-heavy/_work/1a08dbbfa7b389cf/act/workflow/4.sh: line 5: make: command not found"),
                ("docker_missing", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"),
                ("test_or_compile", "** TEST EXECUTE FAILED **"),
                ("policy", "qualification receipt failed: promotion PR identity, route, immutable tips or ancestry mismatch"),
                ("upstream", "selection did not complete"),
                ("terminated", "⚙️ [runner]: git worktree add error: Preparing worktree (detached HEAD 11d5960): signal: terminated")):
            with self.subTest(cause=cause):
                found = failures.classify(log_of(line))
                self.assertEqual((found["cause"], found["side"]), (cause, failures.SIDE_OF[cause]))

    def test_verdict_and_gate_jobs_of_december_repeat_another_job(self):
        for line in ("a shard could not run its partition (failure)",
                     "Selected Rust units did not pass: failure",
                     "Required preflight did not pass: failure",
                     "- incomplete: shard receipts [1, 2, 3, 4, 6] do not cover 1..6",
                     "every required Rust case needs a positive pass; baseline failures cannot authorize promotion"):
            with self.subTest(line=line):
                found = failures.classify(log_of(line))
                self.assertEqual((found["cause"], found["side"]), ("upstream", failures.ECHO))
        for line in ("Selected Rust units did not pass: skipped", "shard receipts [1, 2, 3, 4, 5, 6] cover 1..6",
                     "help: to generate the lock file without accessing the network, remove the --locked flag"):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of(line))["cause"], "unclassified")

    def test_a_unit_verdict_that_failed_is_repeated_by_the_job_after_it(self):
        found = failures.classify(log_of("select=success build=true shard=success verdict=failure", "the verdict ended with failure"))
        self.assertEqual((found["cause"], found["side"]), ("upstream", failures.ECHO))
        self.assertEqual(failures.classify(log_of("ok 3 - says the verdict ended with failure once"))["cause"], "unclassified")

    def test_a_model_check_out_of_time_is_read_only_where_it_ended_the_step(self):
        timeout = MODEL_CHECK
        # Task 103037: the preflight's own passing tests print other rows' words before it.
        found = failures.classify(log_of("ReceiptError: not adopted", REAL_LINES["new_test_failure"], timeout))
        self.assertEqual((found["cause"], found["side"]), ("model_check_timeout", failures.UNKNOWN))
        # Something the step printed after it decided the job.
        found = failures.classify(log_of(timeout, REAL_LINES["policy"]))
        self.assertEqual(found["cause"], "policy")

    def test_the_preflight_s_verdict_line_wins_over_the_words_its_tests_print(self):
        words = ("ReceiptError: not adopted", REAL_LINES["new_test_failure"], "AssertionError: x", "MAIN-UNIT-END final")
        for cause in ("python_units", "formal_mapping"):
            verdict = REAL_LINES[cause].partition("\n")[0]
            with self.subTest(cause=cause):
                found = failures.classify(log_of(*words, verdict))
                self.assertEqual((found["cause"], found["side"], found["line"]),
                                 (cause, failures.CHANGE, verdict[:failures.LINE_CHARS]))
                # Printed by a test of the runner, it decides nothing.
                self.assertEqual(failures.classify(log_of(verdict, REAL_LINES["policy"]))["cause"], "policy")
        units = "Python units failed: 1: operations:setUpClass (test_x.Case)"
        for refusal in ("Main Python receipt refused: Unknown pending unit outcome",
                        "Python receipt refusal: ReceiptError: Unknown unit outcome"):
            found = failures.classify(log_of(*words, units, refusal))
            self.assertEqual((found["cause"], found["line"]), ("python_units", units))
        # What broke the runner under the tests still comes first.
        self.assertEqual(failures.classify(log_of(REAL_LINES["disk_full"], units))["cause"], "disk_full")

    def test_a_refusal_does_not_explain_a_job_that_was_stopped_or_went_silent(self):
        # Jobs 206633, 213662 and 221710 (out of time) and 175557 (silent): the word is a passing test's.
        word = "Prior worker proof candidate not adopted (ReceiptError); checking older evidence"
        for ending, cause in ((REAL_LINES["timed_out"], "timed_out"), (REAL_LINES["terminated"], "terminated"),
                              ("⚙️ [runner]: exitcode '143': failure", "terminated"), (FATAL, "policy")):
            with self.subTest(ending=ending):
                self.assertEqual(failures.classify(STEP + stamped(word, "test_a ... ok", ending))["cause"], cause)
        silent = stamped(RECEIVED) + STEP + stamped(word, "test_a ... ok")
        self.assertEqual(failures.classify(silent)["cause"], failures.SILENT)
        self.assertEqual(failures.classify(silent, cut=True)["cause"], "policy")

    def test_a_job_stopped_inside_the_unit_runner_blames_no_change(self):
        # Job 238474, 2026-12-27: the preflight's passing tests print every change row's words.
        words = ("- NEW failure (`app`, passes at the merge-base): `app t::new`", "AssertionError: 'fail' == 'fail'",
                 "FAILED (failures=1)", "Store verdict: x")
        units = "operations: discovered=2660, historical-passes=0, pending=2660"
        for ending, cause in ((REAL_LINES["timed_out"], "timed_out"), (REAL_LINES["terminated"], "terminated")):
            with self.subTest(ending=ending):
                self.assertEqual(failures.classify(STEP + stamped(units, *words, ending))["cause"], cause)
                # A fault of the runner is still named, and so is a failure outside the unit runner.
                self.assertEqual(failures.classify(STEP + stamped(units, REAL_LINES["disk_full"], ending))["cause"], "disk_full")
                self.assertEqual(failures.classify(STEP + stamped(words[1], ending))["cause"], "test_or_compile")
        self.assertEqual(failures.classify(log_of(units, words[1]))["cause"], "test_or_compile")
        # Gone silent, with the runner's own line further back than the part of the log that is read.
        silent = stamped(RECEIVED) + STEP + stamped(units, *["test_a ... ok"] * 2000, *words, "test_b ... ok")
        self.assertGreater(len(silent), failures.TAIL_BYTES)
        self.assertEqual(failures.classify(silent)["cause"], failures.SILENT)

    def test_a_new_failure_wins_over_an_environment_sensitive_one(self):
        both = failures.classify(log_of(REAL_LINES["environment_sensitive"], REAL_LINES["new_test_failure"]))
        self.assertEqual((both["cause"], both["side"]), ("new_test_failure", failures.CHANGE))
        quoted = failures.classify(log_of("ok 4 - prints - ENVIRONMENT-SENSITIVE failure (`x`, ...)"))
        self.assertEqual(quoted["cause"], "unclassified")

    def test_gradle_reports_a_failed_check(self):
        for line in (REAL_LINES["gradle_check"], "> Lint found errors in the project; aborting build."):
            with self.subTest(line=line):
                found = failures.classify(log_of(line))
                self.assertEqual((found["cause"], found["side"]), ("gradle_check", failures.CHANGE))
                self.assertEqual(failures.classify(log_of(REAL_LINES["disk_full"], line))["cause"], "disk_full")
        for line in ("> Task :app:lintDebug FAILED", "example: " + REAL_LINES["gradle_check"]):
            self.assertEqual(failures.classify(log_of(line))["cause"], "unclassified")

    def test_android_failures_and_dependent_verdicts(self):
        android = REAL_LINES["android_instrumentation"]
        receipts = "Store shard failed: expected 12 receipts; found 10"
        gate = "The complete instrumented Rust qualification did not pass."
        for line in (receipts, gate):
            self.assertEqual(failures.classify(log_of(line))["side"], failures.ECHO)
            self.assertEqual(failures.classify(log_of(REAL_LINES["disk_full"], line))["cause"], "disk_full")
        for line in (android, receipts, gate):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of("example: " + line))["cause"], "unclassified")
                self.assertEqual(failures.classify("TESTZ " + line)["cause"], "unclassified")
        for line in ("Tests run: 111,  Failures: 0", "Tests run: 111,  Failures: 02", receipts + " in the example"):
            self.assertEqual(failures.classify(log_of(line))["cause"], "unclassified")

    def test_a_crashed_compiler_is_not_a_compile_failure_of_the_change(self):
        ended = "error: could not compile `plurx-core` (lib)"
        bins = "/usr/local/rustup/toolchains/1.97.1-x86_64-unknown-linux-gnu/bin"
        died = "  process didn't exit successfully: `{} --crate-name x src/lib.rs` (signal: {})"
        for line in (REAL_LINES["compiler_crash"],
                     "#12 4367.2 error: rustc interrupted by SIGSEGV, printing backtrace",
                     # Job 233317: clippy-driver prints no report of its own.
                     died.format(f"{bins}/clippy-driver {bins}/rustc", "11, SIGSEGV: invalid memory reference"),
                     died.format(f"{bins}/rustc", "7, SIGBUS: access to undefined memory"),
                     died.format(f"{bins}/rustc", "10, SIGBUS: access to undefined memory"),
                     died.format(f"{bins}/rustc", "4, SIGILL: illegal instruction"),
                     "sccache: Compile terminated by signal 11",
                     # Job 239337: opcode 0x33 with bit 22 set.
                     "rustc-LLVM ERROR: Cannot select: 0x7c4c0f54c230: ch,glue = <<Unknown Target Node #4194355>> 0x7c4c0f54c690"):
            with self.subTest(line=line):
                found = failures.classify(log_of(line, ended))
                self.assertEqual((found["cause"], found["side"]), ("compiler_crash", failures.UNKNOWN))
        # A test that crashes or quotes a crash, a compiler that only refuses the code, and one killed for memory.
        for line, cause in (("quoted #12 4367.2 " + REAL_LINES["compiler_crash"], "test_or_compile"),
                            (died.format("/workspace/target/debug/deps/x-1", "11, SIGSEGV: invalid memory reference"), "test_or_compile"),
                            (f"  process didn't exit successfully: `{bins}/rustc --crate-name x` (exit status: 1)", "test_or_compile"),
                            ('  assert "' + died.format(f"{bins}/rustc", "11, SIGSEGV: x").strip() + '" in out', "test_or_compile"),
                            ("sccache: Compile terminated by signal 9", "oom_kill"),
                            (died.format(f"{bins}/rustc", "9, SIGKILL: kill"), "oom_kill")):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of(line, ended))["cause"], cause)

    def test_new_rows_keep_their_place_in_the_order(self):
        compile_error = REAL_LINES["test_or_compile"]
        self.assertEqual(failures.classify(log_of(compile_error, REAL_LINES["docker_missing"]))["cause"], "docker_missing")
        self.assertEqual(failures.classify(log_of(compile_error, REAL_LINES["ui_baseline"]))["cause"], "ui_baseline")
        self.assertEqual(failures.classify(log_of(REAL_LINES["ui_baseline"], REAL_LINES["oom_kill"]))["cause"], "oom_kill")
        for lines in ((compile_error, REAL_LINES["lock_stale"]), (REAL_LINES["lock_stale"], compile_error)):
            self.assertEqual(failures.classify(log_of(*lines))["cause"], "lock_stale")

    def test_a_checkout_killed_before_any_step_is_read_from_the_end_of_the_log(self):
        # Task 42203 as logged: act names no failing step, so the tail decides.
        log = stamped(
            "Runner 606d9eb0 (version:v13.2.0) received task 42203 of job select, triggered by event: workflow_call",
            "☁️  git fetch 'https://data.forgejo.org/actions/checkout' skipped; ref=11d5960a cached",
            "⚙️ [runner]: git worktree add error: Preparing worktree (detached HEAD 11d5960): signal: terminated",
            "🏁  Job failed")
        found = failures.classify(log)
        self.assertEqual((found["cause"], found["side"]), ("terminated", failures.UNKNOWN))

    def test_text_that_only_names_these_errors_is_not_the_cause(self):
        for line in ("make: Entering directory '/workspace'",
                     "assert 'Cannot connect to the Docker daemon' in stderr",
                     "docs: failed to connect to the docker API at unix:// means the socket is not mounted",
                     "git worktree add error: Preparing worktree (detached HEAD 11d5960): exit status 128",
                     ):
            with self.subTest(line=line):
                self.assertNotIn(failures.classify(log_of(line))["cause"],
                                 {"tool_missing", "docker_missing", "terminated"})

    def test_a_runner_cause_wins_over_the_compiler_error_it_produced(self):
        found = failures.classify(log_of(REAL_LINES["test_or_compile"], REAL_LINES["disk_full"]))
        self.assertEqual((found["cause"], found["side"]), ("disk_full", failures.RUNNER))

    def test_a_full_disk_is_read_from_the_errno_sentence_in_every_spelling(self):
        # Tasks 63927 (the runner's own mkdir, Go) and 63921 (Node) on gha-workstation-android-01, 2026-12-11.
        for line in ("mkdir /opt/forgejo-runner-05/_work/3378ae57b1157f78: no space left on device",
                     "::warning::ENOSPC: no space left on device, mkdir '/opt/forgejo-runner-05/_work/641d/tmp/5e1a'"):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of(line))["cause"], "disk_full")
        # A runner that cannot make the job's work directory prints only that line: no step, no act verdict.
        self.assertEqual(failures.classify(stamped("workflow prepared", "mkdir /opt/r/_work/x: no space left on device"))["cause"],
                         "disk_full")

    def test_a_tool_cache_cargo_may_not_read_is_the_runner_s_cache(self):
        # Task 72546 on gha-worker1-plurx-heavy-01, 2026-12-16: cargo prints the refusal over four lines.
        refused = ("\x1b[1m\x1b[91merror\x1b[0m: failed to open `/opt/forgejo-plurx-heavy/tool-cache/plurx-ci/cargo/"
                   "gha-worker1-plurx-heavy-01-uid1000/rust-1.97.1/cargo-home/registry/cache/index.crates.io-1949cf8c6b5b557f/"
                   "bytecheck-0.6.12.crate`")
        found = failures.classify(log_of(refused, "", "Caused by:", "  Permission denied (os error 13)",
                                         "make: *** [Makefile:274: cluster-wal-check] Error 101"))
        self.assertEqual((found["cause"], found["side"]), ("cache_owner", failures.RUNNER))
        # The same refusal on a file the job itself made is the job's, not the runner's cache.
        own = "error: failed to open `/workspace/example/api/target/debug/x.rlib`"
        found = failures.classify(log_of(own, "", "Caused by:", "  Permission denied (os error 13)"))
        self.assertNotEqual(found["cause"], "cache_owner")
        # Nor is a directory of the job's own project that happens to be called tool-cache.
        own = "error: failed to open `/workspace/proj/tool-cache/x.rs`"
        found = failures.classify(log_of(own, "", "Caused by:", "  Permission denied (os error 13)"))
        self.assertNotEqual(found["cause"], "cache_owner")

    def test_rustc_and_rm_refused_in_the_tool_cache_are_the_runner_s_cache(self):
        cache = "/opt/forgejo-plurx-heavy/tool-cache/plurx-ci/cargo/gha-worker1-plurx-heavy-01-uid1000/rust-1.97.1"
        source = f"{cache}/cargo-home/registry/src/index.crates.io-1949cf8c6b5b557f/fnv-1.0.7/lib.rs"
        # Task 73792, 2026-12-17: the compile error that follows is only the consequence.
        found = failures.classify(log_of(
            f"\x1b[1m\x1b[91merror\x1b[0m\x1b[1m: couldn't read `{source}`: Permission denied (os error 13)\x1b[0m",
            "error: could not compile `fnv` (lib) due to 1 previous error"))
        self.assertEqual((found["cause"], found["side"]), ("cache_owner", failures.RUNNER))
        self.assertIn("couldn't read", found["line"])
        found = failures.classify(log_of(
            f"rm: cannot remove '{cache}/coverage/target/llvm-cov-target/.rustc_info.json': Permission denied"))
        self.assertEqual((found["cause"], found["side"]), ("cache_owner", failures.RUNNER))
        self.assertTrue(found["line"].startswith("rm: cannot remove"), found["line"])
        for line in ("error: couldn't read `/workspace/example/api/tool-cache/lib.rs`: Permission denied (os error 13)",
                     f"error: couldn't read `{source}`: No such file or directory (os error 2)",
                     "rm: cannot remove '/workspace/example/api/target/x': Permission denied",
                     f"assert err == \"rm: cannot remove '{cache}/x': Permission denied\"",
                     f"assert err == \"error: couldn't read `{source}`: Permission denied (os error 13)\""):
            with self.subTest(line=line):
                self.assertNotEqual(failures.classify(log_of(line))["cause"], "cache_owner")
        # A refusal the step survived is not what failed it.
        found = failures.classify(log_of(f"rm: cannot remove '{cache}/x': Permission denied",
                                         "error: could not compile `plurxd` (lib) due to 1 previous error"))
        self.assertEqual((found["cause"], found["side"]), ("test_or_compile", failures.CHANGE))

    def test_a_lock_left_in_the_action_cache_is_the_runner_s(self):
        # Task 75478 on gha-worker1-plurx-heavy-01, 2026-12-18: act could not fetch an action into its
        # cache, so the job ended without a failing step of its own.
        lock = ("⚙️ [runner]: could not fetch remote 'origin': fatal: Unable to create '/opt/forgejo-plurx-heavy/_work/94/"
                "4c17efcdeb50b4e2c85fc1785eb120b7a1ba6ba7929352adae8ea80763a39e/shallow.lock': File exists.\\n\\nAnother git "
                "process seems to be running in this repository, e.g.\\nan editor opened by 'git commit'.: exit status 128")
        log = STEP + stamped("Cargo target cache: runner-local, empty", lock,
                             "⭐ Run Post Check out the candidate", "  ✅  Success - Post Check out the candidate", "🏁  Job failed")
        found = failures.classify(log)
        self.assertEqual((found["cause"], found["side"]), ("action_cache_lock", failures.RUNNER))
        # The job's own git meeting a lock in its own checkout is not the runner's action cache,
        # nor is another lock file act names, nor a test that quotes the line.
        for line in ("fatal: Unable to create '/workspace/example/api/.git/shallow.lock': File exists.",
                     "⚙️ [runner]: could not fetch remote 'origin': fatal: Unable to create '/opt/r/_work/94/x/index.lock': "
                     "File exists.",
                     "assert \"[runner]: could not fetch remote 'origin': fatal: Unable to create '/a/shallow.lock': "
                     "File exists\" in out"):
            with self.subTest(line=line):
                self.assertNotEqual(failures.classify(log_of(line))["cause"], "action_cache_lock")

    def test_an_action_act_could_not_write_out_is_the_runner_s(self):
        # Task 101035, 2026-12-26: act could not write its checkout of an action,
        # and the job ended without a failing step of its own.
        real = REAL_LINES["action_checkout_write"]
        log = STEP + stamped("ci-source-times: every source is new to this target", real,
                             "⭐ Run Post Check out the candidate", "  ✅  Success - Post Check out the candidate", "🏁  Job failed")
        found = failures.classify(log)
        self.assertEqual((found["cause"], found["side"]), ("action_checkout_write", failures.RUNNER))
        # Another end of the same command, the job's own git, and a test that quotes the line are not.
        for line in ("⚙️ [runner]: git worktree add error: Preparing worktree (detached HEAD 6323deb): signal: terminated",
                     "error: unable to write file dist/restore.js",
                     f"assert {real!r} in out"):
            with self.subTest(line=line):
                self.assertNotEqual(failures.classify(log_of(line))["cause"], "action_checkout_write")

    def test_a_buildx_builder_that_never_boots_is_the_runner_s(self):
        # Task 74680 on gha-worker1-plurx-heavy-01, 2026-12-17.
        found = failures.classify(log_of(
            "#1 creating container buildx_buildkit_plurx-gha-worker1-plurx-heavy-010",
            '#1 39.14 error: failed to list workers: Unavailable: connection error: desc = "transport: Error while dialing: '
            'dial unix /run/buildkit/buildkitd.sock: connect: no such file or directory"',
            "#1 ERROR: exit code 1", "::error::ERROR: exit code 1"))
        self.assertEqual((found["cause"], found["side"]), ("buildkit_boot", failures.RUNNER))
        # Another socket, or a job's own buildkit test naming only the first words, is not it.
        for line in ('error: failed to list workers: Unavailable: connection error: desc = "transport: Error while dialing: '
                     'dial unix /tmp/test/buildkitd.sock: connect: no such file or directory"',
                     "error: failed to list workers: Unavailable",
                     'error: failed to list workers: Unavailable: connection error: desc = "error reading server preface: '
                     'raw-read unix @->/tmp/test/buildkitd.sock: use of closed network connection"'):
            with self.subTest(line=line):
                self.assertNotEqual(failures.classify(log_of(line))["cause"], "buildkit_boot")

    def test_a_buildx_builder_whose_socket_closed_while_booting_is_the_runner_s(self):
        # Task 99427 on gha-worker1-plurx-heavy-01, 2026-12-25.
        found = failures.classify(log_of(
            "#1 [internal] booting buildkit",
            '#1 69.15 ' + chr(0) * 400 + 'error: failed to list workers: Unavailable: connection error: desc = "error reading server preface: '
            'raw-read unix @->/run/buildkit/buildkitd.sock: use of closed network connection"',
            "#1 ERROR: exit code 1", "::error::ERROR: exit code 1"))
        self.assertEqual((found["cause"], found["side"]), ("buildkit_boot", failures.RUNNER))
        self.assertTrue(found["line"].startswith("error: failed to list workers"), found["line"])

    def test_a_workflow_a_test_prints_is_not_a_root_owned_workspace(self):
        # Task 100390, 2026-12-26: a contract test that failed printed the workflow it read.
        found = failures.classify(log_of(
            "AssertionError: 'continue-on-error' unexpectedly found in '  check:\\n    run: |\\n      if [ \"${owner%%:*}\" = 0 ]; "
            "then\\n        echo \\'::error::No non-root mounted workspace owner; refusing to leave root-owned runner files\\'\\n'"))
        self.assertEqual((found["cause"], found["side"]), ("test_or_compile", failures.CHANGE))

    def test_a_mirror_refusal_the_step_survived_does_not_decide_it(self):
        refused = ("E: Failed to fetch mirror+file:/etc/apt/plurx-debian.mirrors/dists/bookworm-updates/InRelease  403  Forbidden "
                   "[IP: 127.0.0.1 3128]",
                   "E: The repository 'mirror+file:/etc/apt/plurx-debian.mirrors bookworm-updates InRelease' is not signed.")
        # Task 85818: apt's complaints are the last thing the step says.
        self.assertEqual(failures.classify(log_of(*refused))["cause"], "egress")
        note = "N: Updating from such a repository can't be done securely, and is therefore disabled by default."
        self.assertEqual(failures.classify(log_of(*refused, note))["cause"], "egress")
        # Task 99603, 2026-12-25: an optional install was refused, and a test failed afterwards.
        found = failures.classify(log_of(*refused, "E: Package 'gdb' has no installation candidate",
                                         "Rust units development check: 1 passed, 1 failed.",
                                         "::error::The development check has failures or unrun tests"))
        self.assertEqual(found["cause"], "unclassified")

    def test_a_job_image_pull_that_breaks_off_is_the_runner_s(self):
        # Three forms of 2026-12-20; act prints nothing after them.
        for line in ('failed to resolve reference "127.0.0.1:3000/example/api-ci@sha256:6a": failed to do request: Head '
                     '"https://127.0.0.1:3000/v2/example/api-ci/manifests/sha256:6a": EOF',
                     'failed to resolve reference "127.0.0.1:3000/example/api-ci@sha256:6a": failed to authorize: '
                     'failed to fetch oauth token: Post "http://127.0.0.1:3000/v2/token": EOF',
                     'failed to copy: httpReadSeeker: failed open: failed to do request: Get "https://127.0.0.1:3000/v2/x": '
                     'read tcp 10.0.2.15:42758->127.0.0.1:3000: read: connection reset by peer'):
            with self.subTest(line=line):
                found = failures.classify(stamped(RECEIVED, "Error response from daemon: " + line))
                self.assertEqual((found["cause"], found["side"]), ("registry_read", failures.RUNNER))
        # A step's own docker pull prints the very same line: that is the job's registry, not the runner's.
        self.assertEqual(failures.classify(log_of(REAL_LINES["registry_read"]))["cause"], "unclassified")

    def test_a_task_the_forge_closed_is_read_only_from_the_line_itself(self):
        found = failures.classify(log_of(REAL_LINES["forge_closed"]))
        self.assertEqual((found["cause"], found["side"]), ("forge_closed", failures.RUNNER))
        quoted = f"AssertionError: '{REAL_LINES['forge_closed']}' not found in out"
        self.assertEqual(failures.classify(log_of(quoted))["cause"], "test_or_compile")

    def test_act_s_action_fetch_and_a_guest_s_refused_mirror_are_egress(self):
        for line in ("⚙️ [runner]: could not fetch remote 'origin': fatal: unable to access "
                     "'https://data.forgejo.org/forgejo/download-artifact/': gnutls_handshake() failed: The TLS connection was "
                     "non-properly terminated.: exit status 128",
                     "⚙️ [runner]: unable to probe object format for https://github.com/Swatinem/rust-cache: ls-remote failed "
                     "https://github.com/Swatinem/rust-cache: fatal: unable to access 'https://github.com/Swatinem/rust-cache/': "
                     "gnutls_handshake() failed: The TLS connection was non-properly terminated.: exit status 128",
                     "E: Failed to fetch mirror+file:/etc/apt/plurx-debian.mirrors/dists/bookworm/InRelease  403  Forbidden "
                     "[IP: 127.0.0.1 3128]"):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of(line))["cause"], "egress")
        # A `uses:` typo, the job's own git, a mirror that itself refuses and quoted output are not the runner's network.
        for line in ("⚙️ [runner]: could not fetch remote 'origin': fatal: unable to access 'https://githbu.com/a/b/': "
                     "Could not resolve host: githbu.com",
                     "⚙️ [runner]: could not fetch remote 'origin': fatal: unable to access 'https://github.com/a/gone/': "
                     "The requested URL returned error: 404",
                     "expected 'E: Failed to fetch mirror+file:/x  403  Forbidden [IP: 127.0.0.1 3128]'",
                     "fatal: unable to access 'https://example.org/x/': The requested URL returned error: 403",
                     "E: Failed to fetch http://deb.debian.org/debian/dists/x/InRelease  403  Forbidden [IP: 151.101.2.132 80]"):
            with self.subTest(line=line):
                self.assertEqual(failures.classify(log_of(line))["cause"], "unclassified")

    def test_an_action_host_s_5xx_while_act_looks_it_up_is_egress(self):
        # Task 94491, 2026-12-24.
        line = ("⚙️ [runner]: unable to probe object format for https://data.forgejo.org/forgejo/download-artifact: ls-remote "
                "failed https://data.forgejo.org/forgejo/download-artifact: error: RPC failed; HTTP 502 curl 22 The requested "
                "URL returned error: 502\\nfatal: expected flush after ref listing: exit status 128")
        found = failures.classify(stamped(RECEIVED, line, "🏁  Job failed"))
        self.assertEqual((found["cause"], found["side"]), ("egress", failures.RUNNER))
        # A 404 is the change's own `uses:`; the job's own git and quoted output are not act's.
        for other in (line.replace("502", "404"), line.replace("⚙️ [runner]: ", ""), f"expected '{line}'"):
            with self.subTest(line=other):
                self.assertEqual(failures.classify(log_of(other))["cause"], "unclassified")

    def test_an_action_host_s_5xx_during_act_s_fetch_is_egress(self):
        # Task 97263, 2026-12-25.
        line = ("⚙️ [runner]: could not fetch remote 'origin': error: RPC failed; HTTP 502 curl 22 The requested URL returned "
                "error: 502\\nfatal: expected 'packfile': exit status 128")
        found = failures.classify(stamped(RECEIVED, line, "🏁  Job failed"))
        self.assertEqual((found["cause"], found["side"]), ("egress", failures.RUNNER))
        # A 404 is the change's own `uses:`; the job's own git and quoted output are not act's.
        for other in (line.replace("502", "404"), line.replace("⚙️ [runner]: ", ""), f"expected '{line}'"):
            with self.subTest(line=other):
                self.assertEqual(failures.classify(log_of(other))["cause"], "unclassified")

    def test_a_keychain_that_refuses_access_is_not_a_missing_certificate(self):
        # Task 100524, 2026-12-26: Xcode's account-manager line inside the playbook's JSON result.
        real = REAL_LINES["keychain_access"]
        line = 'fatal: [localhost]: FAILED! => {"changed": true, "msg": "non-zero return code", "stderr": "2026-12-25 ' + real + '"}'
        found = failures.classify(log_of(line))
        self.assertEqual((found["cause"], found["side"]), ("keychain_access", failures.RUNNER))
        # Another keychain error code, the bare code, and a test that quotes the inner error are not this.
        for other in (line.replace("-25308", "-25300"), "exit status -25308",
                      'XCTAssertEqual failed: "Error Domain=DVTSecErrorDomain Code=-25308 " - test result: FAILED'):
            with self.subTest(line=other):
                self.assertNotEqual(failures.classify(log_of(other))["cause"], "keychain_access")

    def test_a_failed_swift_compile_is_not_the_keychain_s(self):
        # Task 98483, 2026-12-25: Xcode complained about the keychain and went on; what ended the
        # archive was the compiler. A refused account that did end one stays the keychain's.
        complaint = REAL_LINES["keychain_access"].partition("\\nerror: ")[0]
        archive = "\\n** ARCHIVE FAILED **\\n\\n\\nThe following build commands failed:\\n\\t"
        swift = 'fatal: [localhost]: FAILED! => {"stderr": "' + complaint + archive + 'SwiftCompile normal arm64 Compiling\\\\ App.swift"}'
        found = failures.classify(log_of(swift))
        self.assertEqual((found["cause"], found["side"]), ("test_or_compile", failures.CHANGE))
        self.assertEqual(failures.classify(log_of('fatal: "' + complaint + '"'))["cause"], "unclassified")
        refused = ('fatal: [localhost]: FAILED! => {"stderr": "' + complaint + "\\n/x/plurx.xcodeproj: error: No Accounts: Add a new "
                   "account in Accounts settings." + archive + 'Archiving project plurx with scheme plurx-tvOS"}')
        self.assertEqual(failures.classify(log_of(refused))["cause"], "keychain_access")

    def test_the_playback_lab_and_the_store_union_check_name_a_failed_test(self):
        # Task 92112 of 2026-12-23, and the union check that repeats a Store shard (93777, 2026-12-24).
        for cause, line in (
                ("test_or_compile", "RESULT  0/1 passed · outcome browser_playback"),
                ("test_or_compile", "RESULT  2/3 passed · outcome browser_playback"),
                ("upstream", "Store shard failed: Store shard 3 did not pass assigned test "
                             "clustered_page_read_primitives_have_bounded_client_calls")):
            with self.subTest(line=line):
                found = failures.classify(log_of(line))
                self.assertEqual((found["cause"], found["side"]), (cause, failures.SIDE_OF[cause]))
        self.assertEqual(failures.classify(log_of("RESULT  1/1 passed · outcome passed"))["cause"], "unclassified")

    def test_a_log_that_just_stops_is_a_silent_runner(self):
        # Tasks 86447 (in the image pull) and 86422 (mid-compile) of 2026-12-22: nothing after these lines.
        for last in ("  🐳  docker pull image=127.0.0.1:3000/example/api-ci@sha256:6a platform=linux/amd64 forcePull=false",
                     "   Compiling plurxd-http v0.12.0 (/workspace/example/api/crates/plurxd-http)",
                     "   Compiling thiserror v2.0.19"):
            with self.subTest(last=last):
                log = stamped(RECEIVED, "workflow prepared") + STEP + stamped(last)
                found = failures.classify(log)
                self.assertEqual((found["cause"], found["side"]), (failures.SILENT, failures.RUNNER))
                self.assertEqual(failures.classify(log, cut=True)["cause"], "unclassified")
                # act closed the job, named the step that ended it, or the last line gives a reason: not a silence.
                for more in ("🏁  Job failed", FATAL, "docker create refused: some new reason",
                             "⚙️ [runner]: Error: unable to resolve action ref", "fatal: could not read Username",
                             "thread 'main' panicked at src/x.rs:1", "Segmentation fault (core dumped)", "SomeNewError: gone"):
                    self.assertEqual(failures.classify(log + stamped(more))["cause"], "unclassified")
        # A cause the log does name still wins, and a log the runner never opened is not a runner gone quiet.
        self.assertEqual(failures.classify(stamped(RECEIVED, REAL_LINES["disk_full"]))["cause"], "disk_full")
        self.assertEqual(failures.classify(stamped("Compiling plurxd"))["cause"], "unclassified")

    def test_a_read_only_work_directory_is_a_read_only_runner(self):
        log = stamped("workflow prepared", "mkdir /opt/forgejo-package-runner/_work/aeeee1895a1a6c5c: read-only file system")
        found = failures.classify(log)
        self.assertEqual((found["cause"], found["side"]), ("fs_readonly", failures.RUNNER))
        self.assertTrue(found["line"].startswith("mkdir /opt/forgejo-package-runner"), found["line"])
        for line in ("assert 'read-only file system' in err",
                     'assert err == "mkdir /opt/r/_work/x: read-only file system"',
                     "  open /proc/sys/foo: read-only file system",
                     "mkdir /mnt/ro/x: read-only file system"):
            with self.subTest(line=line):
                self.assertNotEqual(failures.classify(log_of(line))["cause"], "fs_readonly")

    def test_a_failing_test_that_quotes_enospc_is_not_a_full_disk(self):
        # Task 64144 on gha-workstation-general-04, 2026-12-12: a Makefile test failed and its assertion
        # printed the whole Makefile, which names ENOSPC in a target's description.
        dump = ("AssertionError: Regex didn't match: '^install\\-linux: ## .*' not found in '.PHONY: storage-pressure-check\n"
                "storage-pressure-check: # Root Linux: prove a real ENOSPC cache/scratch device preserves authority\n'")
        found = failures.classify(log_of(dump, "FAILED (failures=1, skipped=1)"))
        self.assertEqual((found["cause"], found["side"]), ("test_or_compile", failures.CHANGE))

    def test_text_from_a_step_that_did_not_end_the_job_never_decides(self):
        compile_error = "error[E0432]: unresolved import `plurx::gone`"
        for benign in ("npm WARN Unable to make request: ECONNRESET, retrying", "test disk::reports_enospc ... ok: ENOSPC",
                       "note: child exited (signal: 9, SIGKILL) as the test expects", REAL_LINES["disk_floor"]):
            with self.subTest(benign=benign):
                earlier = "2026-11-25T13:50:00.0Z ⭐ Run Main Install tools\n" + stamped(benign, "  ✅  Success - Main Install tools")
                found = failures.classify(earlier + log_of(compile_error))
                self.assertEqual((found["cause"], found["side"]), ("test_or_compile", failures.CHANGE))
        allowed = ("2026-11-25T13:50:00.0Z ⭐ Run Main Fetch the earlier receipt\n" + stamped(
            REAL_LINES["artifact_store"], "⚙️ [runner]: Failed to execute step (but continue-on-error is true): RUN exit status 1"))
        self.assertEqual(failures.classify(allowed + log_of(compile_error))["cause"], "test_or_compile")
        after = log_of(compile_error) + stamped("⭐ Run Post Upload", REAL_LINES["disk_full"])
        self.assertEqual(failures.classify(after)["cause"], "test_or_compile")

    def test_a_step_that_printed_its_failure_is_not_explained_by_how_act_stopped_it(self):
        killed = STEP + stamped(REAL_LINES["test_or_compile"], "⚙️ [runner]: exitcode '143': failure")
        self.assertEqual(failures.classify(killed)["cause"], "test_or_compile")
        self.assertEqual(failures.classify(STEP + stamped("Compiling plurxd", "⚙️ [runner]: exitcode '143': failure"))["cause"],
                         "terminated")
        self.assertEqual(failures.classify(STEP + stamped("test a ... ok", REAL_LINES["timed_out"]))["cause"], "timed_out")

    def test_a_log_without_a_failing_step_is_decided_by_its_end(self):
        refused = stamped("workflow prepared", "the --memory 7516192768 option found in the workflow cannot be greater than "
                          "the --memory 4294967296 option from the runner configuration file")
        self.assertEqual(failures.classify(refused)["cause"], "memory_bound")
        early = stamped(REAL_LINES["disk_full"]) + "x" * (failures.TAIL_BYTES + 1)
        self.assertEqual(failures.classify(early)["cause"], "unclassified")

    def test_a_log_with_no_known_cause_points_at_the_failing_step(self):
        self.assertEqual(failures.classify(log_of("catalog ok")),
                         {"cause": "unclassified", "side": failures.UNKNOWN, "step": "Compile the gate", "line": "catalog ok"})
        self.assertEqual(failures.classify(""), {"cause": "unclassified", "side": failures.UNKNOWN, "step": "", "line": ""})

    def test_the_line_is_bounded_and_huge_runs_are_read_in_linear_time(self):
        found = failures.classify(log_of("No space left on device " + "x" * 5000))
        self.assertEqual(len(found["line"]), failures.LINE_CHARS)
        started = time.process_time()
        for hostile in ("1" * 2_000_000, "failed to create container: " * 70_000, "a" * 2_000_000 + "\n" + FATAL,
                        "failed to open `/opt/forgejo-" * 70_000, "\nmkdir /" + ":" * 2_000_000,
                        "E: Failed to fetch x 403  Forbidden [IP: 127.0.0.1 3128]\n" * 30_000):
            self.assertEqual(failures.classify(hostile)["cause"], "unclassified")
        self.assertLess(time.process_time() - started, 5)

    def test_summary_orders_runner_causes_first_and_names_the_runners(self):
        rows = [row(1, "policy", NOW - 50), row(2, "disk_floor", NOW - 40, "worker2"),
                row(3, "disk_floor", NOW - 30, "worker2"), row(4, "disk_floor", NOW - 20, "worker1"),
                row(5, "unclassified", NOW - 10, None)]
        view = failures.summarize(rows, now=NOW, days=7)
        self.assertEqual([entry["cause"] for entry in view["causes"]], ["disk_floor", "policy", "unclassified"])
        self.assertEqual(view["by_side"], {"runner": 3, "change": 1, "echo": 0, "unknown": 1})
        first = view["causes"][0]
        self.assertEqual((first["count"], first["first"], first["last"]), (3, NOW - 40, NOW - 20))
        self.assertEqual(first["runners"], [{"runner": "worker2", "count": 2}, {"runner": "worker1", "count": 1}])
        self.assertEqual(first["example"]["task_id"], 4)
        self.assertEqual(view["causes"][2]["runners"], [{"runner": "unknown", "count": 1}])


def row(task_id, cause, stopped, runner="worker2"):
    return {"task_id": task_id, "job_id": task_id + 100, "repo": "example/alpha", "run_index": 7, "name": "gate",
            "runner": runner, "stopped": stopped, "cause": cause, "side": failures.SIDE_OF[cause],
            "step": "Compile", "line": "x", "classified": NOW}


def task(number, status="failure", stopped=None, job=True, **extra):
    return {"task_id": number, "job_id": number + 100 if job else None, "run_id": 5, "run_index": 7,
            "repo": "example/alpha", "name": f"gate {number}", "status": status, "runner_uuid": "u-worker2",
            "created": NOW - 500, "started": NOW - 400, "stopped": NOW - number if stopped is None else stopped} | extra


class LogForge:
    """Only the log read: every other forge call would be a bug in the ledger step."""
    def __init__(self, logs):
        self.logs, self.asked = logs, []

    def job_log(self, job_id, repo=None, *, limit):
        self.asked.append((job_id, repo, limit))
        answer = self.logs[job_id]
        if isinstance(answer, Exception):
            raise answer
        return answer[:limit], len(answer) > limit


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.collector = Collector({"forge_url": "http://forge", "repo": "example/alpha", "token": "read"},
                                   store=self.store, clock=lambda: NOW)
        self.collector.runners = [{"uuid": "u-worker2", "name": "gha-worker2-plurx-heavy-01"}]

    def classify(self, logs):
        self.collector.forge = LogForge(logs)
        self.collector._classify_failures(NOW)
        return self.collector.forge

    def test_only_failed_jobs_with_a_job_are_read_newest_first_a_few_per_poll(self):
        for number in range(1, 7):
            self.store.upsert_task(task(number))
        self.store.upsert_task(task(7, status="success"))
        self.store.upsert_task(task(8, job=False))
        forge = self.classify({number + 100: log_of(REAL_LINES["disk_floor"]) for number in range(1, 9)})
        self.assertEqual([job for job, _, _ in forge.asked], [101, 102, 103])
        self.assertEqual({repo for _, repo, _ in forge.asked}, {"example/alpha"})
        self.classify({number + 100: log_of(REAL_LINES["oom_kill"]) for number in range(1, 9)})
        rows = self.store.failures_since(0)
        self.assertEqual([r["task_id"] for r in rows], [1, 2, 3, 4, 5, 6])
        self.assertEqual([r["cause"] for r in rows], ["disk_floor"] * 3 + ["oom_kill"] * 3)
        self.assertEqual(rows[0]["runner"], "gha-worker2-plurx-heavy-01")
        self.assertEqual(self.classify({}).asked, [])  # nothing left to read: classified once, never again

    def test_a_job_the_scaler_lost_to_a_spot_interruption_is_named_from_its_record_not_the_log(self):
        # Tasks 51027, 51035 and 51037 (2026-12-02): three general VMs drained at 15:48:01Z, their shards
        # ended with exit 143 at 15:49:52Z. The log alone reads as `terminated`.
        def name(suffix):
            return f"{overflow_view.NAME_PREFIX}i-0{suffix}"
        drain = NOW - 120
        document = {"vms": [{"instance_id": "i-0live", "name": name("live"), "drain_reason": "spot interruption",
                             "drain_started": drain}],
                    "closed": [{"instance_id": "i-0spot", "name": name("spot"), "drain_reason": "spot interruption",
                                "drain_started": drain},
                               {"instance_id": "i-0gone", "name": name("gone"), "drain_reason": "spot interruption",
                                "drain_started": NOW - FAILURE_SETTLE - 100},
                               {"instance_id": "i-0idle", "name": name("idle"), "drain_reason": "idle",
                                "drain_started": drain}]}
        reads = []
        self.collector.overflow_status = lambda now: reads.append(now) or {"document": document}
        killed = STEP + stamped("nextest: PASS", "⚙️ [runner]: exitcode '143': failure", "🏁  Job failed")
        for number, runner, started in ((1, name("spot"), NOW - 400), (2, name("live"), NOW - 400),
                                        (3, name("spot"), NOW - 400), (4, name("idle"), NOW - 400),
                                        (5, name("spot"), drain + 5), (6, "gha-worker2-plurx-heavy-01", NOW - 400)):
            self.store.upsert_task(task(number, runner=runner, started=started))
        logs = {number + 100: killed for number in range(1, 7)} | {
            103: log_of(REAL_LINES["test_or_compile"]), 101: LogGone(404, "/logs", "no log")}
        # A VM that went before the forge kept the log: the record still names the cause.
        self.store.upsert_task(task(1, runner=name("gone"), started=NOW - 2 * FAILURE_SETTLE, stopped=NOW - FAILURE_SETTLE))
        for _ in range(2):
            self.classify(logs)
        rows = {row["task_id"]: row for row in self.store.failures_since(0)}
        self.assertEqual({number: row["cause"] for number, row in rows.items()},
                         {1: failures.SPOT, 2: failures.SPOT, 3: "test_or_compile", 4: "terminated",
                          5: "terminated", 6: "terminated"})
        self.assertEqual((rows[2]["side"], rows[2]["step"]), (failures.RUNNER, "Compile the gate"))
        self.assertEqual(rows[2]["line"], "i-0live: spot interruption, drain began "
                         f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(drain))}; log: ⚙️ [runner]: exitcode '143': failure")
        self.assertEqual(len(reads), 2)  # two polls of three logs each: the status is read once a poll
        self.assertEqual(failures.summarize(list(rows.values()), now=NOW, days=1)["by_side"][failures.RUNNER], 2)
        self.collector.overflow_status = lambda now: {"document": None}  # scaler stopped: the log's answer stands
        self.store.upsert_task(task(7, runner=name("spot")))
        self.classify({107: killed})
        self.assertEqual({row["task_id"]: row["cause"] for row in self.store.failures_since(0)}[7], "terminated")

    def test_a_silent_log_yields_to_a_spot_record_and_is_not_read_from_a_cut_one(self):
        def silent(number, extra=""):
            return stamped(RECEIVED.replace("86447", str(number))) + STEP + stamped("   Compiling plurxd v0.12.0") + extra
        spot = f"{overflow_view.NAME_PREFIX}i-0spot"
        self.collector.overflow_status = lambda now: {"document": {"vms": [], "closed": [
            {"instance_id": "i-0spot", "name": spot, "drain_reason": "spot interruption", "drain_started": NOW - 120}]}}
        self.store.upsert_task(task(1, runner=spot, started=NOW - 400))
        self.store.upsert_task(task(2))
        self.store.upsert_task(task(3))
        with patch("cifleet.collector.FAILURE_LOG_BYTES", 400):
            self.classify({101: silent(1), 102: silent(2), 103: silent(3, "x" * 400)})
        self.assertEqual({row["task_id"]: row["cause"] for row in self.store.failures_since(0)},
                         {1: failures.SPOT, 2: failures.SILENT, 3: "unclassified"})

    def test_a_spot_record_is_not_read_into_jobs_it_does_not_explain(self):
        runner = f"{overflow_view.NAME_PREFIX}i-0spot"
        killed = STEP + stamped("⚙️ [runner]: exitcode '143': failure", "🏁  Job failed")
        own = log_of("a failure no row of the table knows")
        reads = []

        def cause(number, document, log=killed, **fields):
            self.collector.overflow_status = lambda now: reads.append(now) or {"document": document}
            self.store.upsert_task(task(number, **fields))
            self.classify({number + 100: log})
            return {row["task_id"]: row["cause"] for row in self.store.failures_since(0)}.get(number)

        def spot(drain, **extra):
            return {"closed": [{"instance_id": "i-0spot", "name": runner, "drain_reason": "spot interruption",
                                "drain_started": drain} | extra]}
        # It failed by itself 100 s before AWS's notice: the reclaim did not do that.
        self.assertEqual(cause(1, spot(NOW - 50), own, runner=runner, stopped=NOW - 150), "unclassified")
        # A runner that is not an overflow VM never has the scaler's status read for it.
        self.assertEqual(cause(2, spot(NOW - 50), runner="gha-worker2-plurx-heavy-01", stopped=NOW - 10), "terminated")
        self.assertEqual(len(reads), 1)
        # A row the scaler wrote badly is passed over; the log's answer stands and the step goes on.
        for number, drain in ((3, "soon"), (4, None), (5, True), (6, 1e300)):
            self.assertEqual(cause(number, spot(drain), runner=runner, stopped=NOW - 10), "terminated")
        self.assertEqual(cause(7, {"closed": ["i-0spot"], "vms": [None]}, runner=runner, stopped=NOW - 10), "terminated")

    def test_a_status_older_than_the_job_s_end_is_waited_for_before_the_row_is_written(self):
        runner = f"{overflow_view.NAME_PREFIX}i-0spot"
        killed = STEP + stamped("⚙️ [runner]: exitcode '143': failure", "🏁  Job failed")
        vm = {"instance_id": "i-0spot", "name": runner, "drain_reason": "spot interruption", "drain_started": NOW - 110}
        document = {"generated_at": NOW - 130, "closed": []}  # written before the drain and before the job ended
        self.collector.overflow_status = lambda now: {"document": document}
        self.store.upsert_task(task(1, runner=runner, stopped=NOW - 5))
        self.store.upsert_task(task(2, runner=runner, stopped=NOW - FAILURE_SETTLE))  # settled: no longer waited for
        self.classify({101: killed, 102: killed})
        self.assertEqual([(r["task_id"], r["cause"]) for r in self.store.failures_since(0)], [(2, "terminated")])
        self.assertEqual(self.classify({101: killed}).asked, [])  # not before FAILURE_RETRY
        document.update(generated_at=NOW + 30, closed=[vm])
        self.collector.forge = LogForge({101: killed})
        self.collector._classify_failures(NOW + FAILURE_RETRY)
        self.assertEqual(self.store.failures_since(0)[0]["cause"], failures.SPOT)
        self.assertEqual(self.collector.failure_retry, {})
        # A current status that names no drain is an answer.
        document.update(closed=[])
        self.store.upsert_task(task(3, runner=runner, stopped=NOW - 5))
        self.classify({103: killed})
        self.assertEqual({r["task_id"]: r["cause"] for r in self.store.failures_since(0)}[3], "terminated")

    def test_a_missing_log_is_believed_only_once_the_job_has_settled(self):
        self.store.upsert_task(task(1, stopped=NOW - FAILURE_SETTLE))
        self.store.upsert_task(task(2, stopped=NOW - FAILURE_SETTLE + 1))
        gone = LogGone(404, "/logs", "job has not been executed yet")
        self.classify({101: gone, 102: gone})
        rows = self.store.failures_since(0)
        self.assertEqual([(r["task_id"], r["cause"]) for r in rows], [(1, failures.LOG_GONE)])
        self.assertEqual(self.collector.repo_errors(NOW), {})  # a missing log is an answer, not a forge error

    def test_an_unreadable_log_is_never_recorded_waits_longer_each_time_and_holds_nothing_back(self):
        for number in range(1, 6):
            self.store.upsert_task(task(number))
        logs = {101: ForgejoError(0, "/logs", "no answer")} | {n + 100: log_of(REAL_LINES["policy"]) for n in range(2, 6)}
        forge = self.classify(logs)
        self.assertEqual([job for job, _, _ in forge.asked], [101, 102, 103])
        self.assertIn("failure logs", json.dumps(self.collector.repo_errors(NOW)))
        self.assertEqual([job for job, _, _ in self.classify(logs).asked], [104, 105])  # 101 waits; the rest go on
        asked = []
        for later in (FAILURE_RETRY - 1, FAILURE_RETRY, 2 * FAILURE_RETRY, 3 * FAILURE_RETRY, 3 * FAILURE_RETRY + 1):
            self.collector.forge = LogForge(logs)
            self.collector._classify_failures(NOW + later)
            asked.append(len(self.collector.forge.asked))
        self.assertEqual(asked, [0, 1, 0, 1, 0])  # after 60 s, then 120 s after that miss
        self.assertNotIn(1, [r["task_id"] for r in self.store.failures_since(0)])
        self.collector.forge = LogForge({101: log_of(REAL_LINES["disk_full"])})
        self.collector._classify_failures(NOW + 20 * FAILURE_RETRY)
        self.assertEqual(self.store.failures_since(0)[0]["cause"], "disk_full")
        self.assertEqual(self.collector.failure_retry, {})

    def test_a_log_that_now_belongs_to_a_later_attempt_is_not_read_as_this_ones(self):
        self.store.upsert_task(task(1))
        self.store.upsert_task(task(2))
        first = "2026-11-25T13:52:28Z Runner 00000000-0000-4000-8000-000000000001 (version:v13.2.0) received task {} of job gate, triggered by event: push\n"
        self.classify({101: first.format(1) + log_of(REAL_LINES["disk_full"]), 102: first.format(9) + log_of(REAL_LINES["disk_full"])})
        causes = {r["task_id"]: r for r in self.store.failures_since(0)}
        self.assertEqual((causes[1]["cause"], causes[2]["cause"]), ("disk_full", failures.LOG_GONE))
        self.assertIn("task 9", causes[2]["line"])

    def test_a_log_cut_at_the_read_bound_says_its_end_was_not_read(self):
        self.store.upsert_task(task(1))
        self.store.upsert_task(task(2))
        with patch("cifleet.collector.FAILURE_LOG_BYTES", 64):
            forge = self.classify({101: "x" * 65, 102: "x" * 63 + "\ufffd"})  # one byte over; and under, with a bad byte
        self.assertEqual({limit for _, _, limit in forge.asked}, {64})
        lines = {r["task_id"]: r["line"] for r in self.store.failures_since(0)}
        self.assertIn("its end was not read", lines[1])
        self.assertNotIn("not read", lines[2])

    def test_a_ledger_error_inside_a_poll_is_that_repositorys_and_the_forge_stays_up(self):
        self.store.upsert_task(task(1))
        calls = []
        self.collector._classify_failures = lambda now: calls.append(now) or (_ for _ in ()).throw(RuntimeError("database is locked"))
        self.collector.forge = PollForge()
        self.collector.poll()
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.collector.forge_ok, self.collector.forge_error)
        self.assertIn("failure ledger", json.dumps(self.collector.repo_errors(NOW)))

    def test_view_counts_what_is_not_read_yet_and_retention_drops_old_rows(self):
        self.store.upsert_task(task(1))
        self.store.upsert_task(task(2))
        self.store.upsert_task(task(3, repo="example/beta"))
        self.classify({101: log_of(REAL_LINES["disk_floor"]), 102: log_of(REAL_LINES["policy"]),
                       103: log_of(REAL_LINES["disk_floor"])})
        self.store.upsert_task(task(4))
        self.store.upsert_task(task(5, job=False))  # never linked to a job: nothing will read it, so it is not pending
        view = self.collector.failures_view(days=7)
        self.assertEqual((view["total"], view["pending"], view["by_side"]["runner"]), (3, 1, 2))
        self.assertEqual((view["truncated"], view["oldest"]), (False, NOW - 3))
        self.assertEqual(self.collector.failures_view(days=7, repo="example/beta")["pending"], 0)
        self.assertEqual([r["task_id"] for r in view["recent"]], [1, 2, 3])
        self.assertEqual(self.collector.failures_view(days=7, repo="example/beta")["total"], 1)
        self.store.record_failure(row(99, "disk_full", NOW - (TASK_DAYS + 1) * 86400))
        self.store.maintain(NOW)
        self.assertNotIn(99, [r["task_id"] for r in self.store.failures_since(0)])


class PollForge:
    """The least a poll needs: an empty fleet and an empty queue."""
    calls, runner_scope, queue_scope, org, repo_ids = 0, "repo", "repo", None, {}

    def __getattr__(self, name):
        return lambda *args, **kwargs: "v" if name == "version" else []


class JobLogCase(unittest.TestCase):
    def forge(self, answer):
        seen = []

        def opener(request, timeout=None):
            seen.append(request.full_url)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return Forgejo("http://forge", "example/alpha", "t", opener=opener), seen

    def test_reads_at_most_the_limit_and_maps_a_missing_log(self):
        class Body(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False
        forge, seen = self.forge(Body(b"abcdef"))
        self.assertEqual(forge.job_log(7, limit=4), ("abcd", True))
        self.assertEqual(self.forge(Body(b"abcd"))[0].job_log(7, limit=4), ("abcd", False))
        self.assertEqual(self.forge(Body(b"ab\xff"))[0].job_log(7, limit=4), ("ab\ufffd", False))
        self.assertEqual(seen, ["http://forge/api/v1/repos/example/alpha/actions/jobs/7/logs"])
        for status, body, kind in ((404, b"job has not been executed yet", LogGone), (500, b"file does not exist", LogGone),
                                   (500, b"boom", ForgejoError), (401, b"", ForgejoError)):
            error = urllib.error.HTTPError("http://forge", status, "x", {}, io.BytesIO(body))
            with self.subTest(status=status, body=body), self.assertRaises(kind) as raised:
                self.forge(error)[0].job_log(7, limit=4)
            self.assertIs(type(raised.exception), kind)
        self.assertLessEqual(5 * FAILURE_LOG_BYTES, 64 << 20)  # bytes plus decoded text, against the collector's 300M cap


class FailuresHTTPCase(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store.record_failure(row(1, "disk_floor", NOW - 60))
        self.collector = Collector({"forge_url": "http://forge", "repo": "example/alpha", "token": "read"},
                                   store=self.store, clock=lambda: NOW)
        self.collector.rebuild(NOW)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.collector))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_reads_the_ledger_and_refuses_bad_queries(self):
        status, view = self.get("/api/failures")
        self.assertEqual((status, view["days"], view["total"], view["causes"][0]["cause"]), (200, 7, 1, "disk_floor"))
        self.assertEqual(self.get("/api/failures?days=90&repo=example/alpha")[1]["total"], 1)
        self.assertEqual(self.get("/api/failures?repo=example/other")[1]["total"], 0)
        with urllib.request.urlopen(self.base + "/metrics") as response:
            text = response.read().decode()
        self.assertIn('ci_fleet_job_failures{cause="disk_floor",side="runner"} 1', text)
        self.assertIn("ci_fleet_job_failures_unread 0", text)
        self.collector.failures_view = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("database is locked"))
        with urllib.request.urlopen(self.base + "/metrics") as response:
            text = response.read().decode()
        self.assertIn("ci_fleet_forgejo_up", text)  # the other families survive a ledger read that fails
        self.assertNotIn("ci_fleet_job_failures", text)
        for bad in ("days=0", "days=91", "days=x", "days=1&days=2", "repo=nope", "limit=5"):
            with self.subTest(query=bad):
                self.assertEqual(self.get("/api/failures?" + bad)[0], 400)


if __name__ == "__main__":
    unittest.main()
