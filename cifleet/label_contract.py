"""What each runner label promises a job, and the check of live runners against it.

One table is the source: `docs/RUNNER_LABELS.md` is rendered from it
(`python3 -m cifleet.label_contract > docs/RUNNER_LABELS.md`; a test fails when
the two differ), and `breaches` compares it with what each host's agent read
from the runner's own configuration (`execution` in a runner report).

`runs` is how a job that declares no `container:` is executed:
  host  directly on the runner's machine (label scheme `host`); checked
  any   the label does not promise either way; not checked
`docker` says a job may rely on reaching a Docker daemon (`docker`, buildx,
compose) from the place it runs; checked as "the daemon's socket exists on the
runner's machine". A job that declares `container:` always gets that container,
with its own `options`, on either kind of runner.

Add a row here before a workflow asks for a new label, and before a runner
advertises one.
"""

from __future__ import annotations

from typing import NamedTuple

HOST, ANY = "host", "any"


class Label(NamedTuple):
    name: str  # exact label, or a prefix ending in `*`
    group: str
    runs: str
    docker: bool
    promise: str
    basis: str  # where the promise comes from, so a reader can tell a checked fact from a description


LABELS = (
    # -- pools a job chooses --------------------------------------------------
    Label("general", "Pools", HOST, True,
          "The default Linux amd64 pool. No memory or CPU bound of its own: a job that needs one declares "
          "`container:` with its own `--memory`/`--cpus` options (plurx uses 7g, swap 14g, 3 CPUs, 4096 pids).",
          "plurx jobs without a container run `docker buildx`, `docker run` and host cargo here; "
          "ci-fleet `deploy/overflow/vm/config-general.yml.template`"),
    Label("high-cpu", "Pools", HOST, True,
          "A `general` runner meant for image builds and publishes. Always asked for together with `general`. "
          "No core count is declared, so do not size a job by it.",
          "plurx publish jobs (`docker build`, `buildx`, `compose`) without a container"),
    Label("ci-nonvoter-heavy-amd64", "Pools", HOST, True,
          "Heavy Rust and other heavy test lanes on a host that is not a production voter. The pool may span "
          "hosts, so publishing jobs use `ci-nonvoter-release-amd64` instead. A job container sees exactly "
          "`memory.max` 21474836480, no swap, `cpu.max` 400000 100000, cpuset 0-3 and `pids.max` 4096.",
          "the jobs assert these bounds themselves; `deploy/overflow/vm/config.yml.template`; "
          "the non-voter placement is the roster's, not checked here"),
    Label("ci-nonvoter-release-amd64", "Pools", HOST, True,
          "plurx publishing builds (the main and release image publishers' amd64 legs, the media runtime's amd64 "
          "leg, the Linux player APT releases) on one fixed build host that is not a production voter, so a "
          "release never changes build host with queue order. Exactly one runner carries it. Same bounds as "
          "`ci-nonvoter-heavy-amd64`: `memory.max` 21474836480, no swap, `cpu.max` 400000 100000, cpuset 0-3 "
          "and `pids.max` 4096.",
          "the jobs assert these bounds themselves; the single carrier (`gha-worker1-plurx-heavy-01`) and the "
          "non-voter placement are plurx `validation/runner-fleet.toml`'s, not checked here"),
    Label("ci-nonvoter-compile-amd64", "Pools", HOST, True,
          "Compile lanes with the same bounds as `ci-nonvoter-heavy-amd64`, on a host that is not a production voter.",
          "the jobs assert these bounds themselves; the non-voter placement is the roster's, not checked here"),
    Label("ci-nonvoter-archive-amd64", "Pools", HOST, True,
          "plurx's Rust unit archive build, on an AWS VM the overflow scaler launches for that one job and "
          "terminates after it. No home runner carries it. A job container sees exactly `memory.max` 60129542144, "
          "no swap, `cpu.max` 1600000 100000, cpuset 0-15 and `pids.max` 8192.",
          "the runner config sets these bounds (`deploy/overflow/vm/config-archive.yml.template`) and the job asserts them; "
          "plurx `validation/runner-fleet.toml` `scaler_pools`"),
    Label("ci-nonvoter-store", "Pools", HOST, True,
          "Replicated Store lanes on a non-voter host. Host-exclusive: at most one runner per physical host carries it.",
          "plurx `validation/runner-fleet.toml` `host_exclusive_labels`, applied by the capacity planner"),
    Label("ci-topology", "Pools", HOST, True,
          "Cluster topology lanes. Host-exclusive: at most one runner per physical host carries it.",
          "plurx `validation/runner-fleet.toml` `host_exclusive_labels`"),
    Label("ci-store", "Pools", ANY, False,
          "Legacy Store label. Grants nothing: Store workflows ask for `ci-nonvoter-store`.",
          "plurx `validation/runner-fleet.toml`"),
    Label("android-kvm", "Pools", HOST, True,
          "Android emulator lanes: KVM for the emulator, and Docker.",
          "plurx Android jobs run without a container and use `docker`; KVM access is not checked here"),
    Label("unit-memory-16g", "Pools", HOST, True,
          "Unit coverage, which starts its own bounded Docker child with 16 GiB.",
          "plurx `coverage.yml` (`scripts/unit-coverage`)"),
    Label("unit-memory-12g", "Pools", HOST, True,
          "As `unit-memory-16g`, for a 12 GiB child.", "carried beside `unit-memory-16g`; no workflow asks for it today"),
    Label("ci-arm64", "Pools", HOST, True, "Linux arm64 CI lanes.", "plurx matrix jobs use buildx here"),
    Label("release-arm64", "Pools", HOST, True, "Linux arm64 release builds.", "plurx matrix jobs use buildx here"),
    Label("apple", "Pools", HOST, False,
          "macOS host with Xcode and the iOS/tvOS simulators. No Docker.", "plurx Apple jobs"),
    Label("mobile-release", "Pools", HOST, False,
          "macOS host meant to hold the mobile signing identities for store uploads. No Docker.",
          "plurx `mobile-channels.yml`; the identities are not checked here"),
    Label("ci-fleet-plurx-*", "Pools", ANY, False,
          "An ephemeral runner CI Fleet registers for one approved attempt and removes afterwards. "
          "It runs the job in the image the attempt's policy names when the guest has Docker, else on the guest. "
          "A capped container gets the VM's memory less 2 GiB, and the VM is booted from the job's catalog "
          "profile, so that profile is at least the workflow's own container `--memory` plus 2 GiB.",
          "`cifleet/firecracker_guest.py`; the catalog refuses a smaller profile and drift reports one "
          "(`catalog_undersized`); plurx `validation/runner-fleet.toml` `ephemeral_jobs`"),
    # -- facts about the machine ----------------------------------------------
    Label("self-hosted", "Machine", ANY, False, "Every runner of this fleet.", "descriptive"),
    Label("lab", "Machine", ANY, False, "A machine on the lab network.", "descriptive"),
    Label("Linux", "Machine", ANY, False, "Operating system.", "descriptive"),
    Label("macOS", "Machine", ANY, False, "Operating system.", "descriptive"),
    Label("X64", "Machine", ANY, False, "Architecture.", "descriptive"),
    Label("ARM64", "Machine", ANY, False, "Architecture.", "descriptive"),
    Label("ubuntu-24.04", "Machine", ANY, False, "The runner's own OS release (not a job container's).", "descriptive"),
    Label("ubuntu-26.04", "Machine", ANY, False, "The runner's own OS release (not a job container's).", "descriptive"),
    Label("baremetal", "Machine", ANY, False, "The runner service runs on the physical host.", "descriptive"),
    Label("incus", "Machine", ANY, False, "The runner service runs in an Incus VM on its host.", "descriptive"),
    Label("ffmpeg-6", "Machine", ANY, False, "ffmpeg 6 is installed on the runner's machine.", "descriptive; not checked"),
    Label("xcode-27", "Machine", ANY, False, "Xcode 27 is the selected Xcode.", "descriptive; not checked"),
    Label("xcode-27.2", "Machine", ANY, False, "Xcode 27.2 is the selected Xcode.", "descriptive; not checked"),
    Label("primary", "Machine", ANY, False,
          "The Apple runner that normally takes Apple jobs; a standby takes over when it is unhealthy.",
          "plurx `docs/ci/APPLE-RUNNER-FAILOVER.md`"),
    # -- reserved: no workflow should ask for these ---------------------------
    Label("maintenance-*", "Reserved", ANY, False,
          "Parks a runner out of every pool while its host is under maintenance.", "plurx `validation/runner-fleet.toml`"),
    Label("async-proof-owned", "Reserved", ANY, False, "Held for one effort's own runs.", "descriptive; not verified"),
    Label("ci-fleet-qualification-*", "Reserved", ANY, False,
          "CI Fleet's own recovery qualification runner; the suffix is the qualified commit.", "descriptive; not verified"),
)


def find(name: str) -> Label | None:
    for label in LABELS:
        if label.name == name or (label.name.endswith("*") and name.startswith(label.name[:-1])):
            return label
    return None


def breaches(labels: list, execution: dict | None) -> list[str]:
    """What a runner's own configuration does differently from the matrix, as sentences."""
    if not isinstance(execution, dict) or not isinstance(execution.get("labels"), dict):
        return []
    found = []
    promised_docker = []
    for name in labels:
        row = find(name)
        scheme = execution["labels"].get(name)
        if row is None or not isinstance(scheme, str):
            continue
        if row.runs == HOST and scheme != HOST:
            found.append(f"{name} is configured with scheme {scheme[:32]}, so a job without a container does not run "
                         "on the host; the matrix says it does")
        if row.docker:
            promised_docker.append(name)
    if promised_docker and execution.get("docker") is False:
        found.append(f"no Docker daemon socket at /var/run/docker.sock on the machine; "
                     f"{', '.join(promised_docker)} promise Docker")
    return found


def undocumented(labels) -> list[str]:
    return sorted({name for name in labels if isinstance(name, str) and find(name) is None})


def render() -> str:
    lines = ["# Runner labels: what each one promises a job", "",
             "Generated from `cifleet/label_contract.py`; edit the table there and run",
             "`python3 -m cifleet.label_contract > docs/RUNNER_LABELS.md`.", "",
             "Check a new job against this before choosing `runs-on`, and add a row before a workflow asks",
             "for a label that is not here. A job is offered to a runner that carries **every** label it",
             "asks for, so what a job may rely on is the sum of the rows it names.", "",
             "- **Runs a job without `container:`** — *on the host*: directly on the runner's machine, with",
             "  that machine's tools. *not promised*: it may be the host or a container; declare `container:`",
             "  if it matters. A job that declares `container:` always runs in that container with its own",
             "  `options`, on any runner.",
             "- **Docker** — *yes*: the job can reach a Docker daemon (`docker`, buildx, compose) from where it",
             "  runs. *no*: do not rely on it.",
             "- **Checked** — the collector compares the first two columns with each runner's own",
             "  configuration, as its host agent reads it, and lists a runner that differs under Drift",
             "  (`./ci-fleet drift`, kind `label_contract`). Docker is checked as the daemon's socket at",
             "  `/var/run/docker.sock` on the runner's machine. A label registered on the forge with no row",
             "  here is listed too (`labels_undocumented`). Nothing else in a row is checked by CI Fleet:",
             "  the last column says where the promise comes from, and several rows cite the plurx",
             "  repository's workflows and roster, which this repository cannot verify.", ""]
    for group, intro in (("Pools", "Labels a job chooses to get a kind of work done."),
                         ("Machine", "Facts about the machine. They narrow a pool; alone they promise nothing about tools."),
                         ("Reserved", "Not for workflows.")):
        lines += [f"## {group}", "", intro, "",
                  "| Label | Runs a job without `container:` | Docker | What it promises | Where that comes from |",
                  "|---|---|---|---|---|"]
        for label in LABELS:
            if label.group == group:
                lines.append(f"| `{label.name}` | {'on the host' if label.runs == HOST else 'not promised'} | "
                             f"{'yes' if label.docker else 'no'} | {label.promise} | {label.basis} |")
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    print(render(), end="")
