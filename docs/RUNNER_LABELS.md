# Runner labels: what each one promises a job

Generated from `cifleet/label_contract.py`; edit the table there and run
`python3 -m cifleet.label_contract > docs/RUNNER_LABELS.md`.

Check a new job against this before choosing `runs-on`, and add a row before a workflow asks
for a label that is not here. A job is offered to a runner that carries **every** label it
asks for, so what a job may rely on is the sum of the rows it names.

- **Runs a job without `container:`** — *on the host*: directly on the runner's machine, with
  that machine's tools. *not promised*: it may be the host or a container; declare `container:`
  if it matters. A job that declares `container:` always runs in that container with its own
  `options`, on any runner.
- **Docker** — *yes*: the job can reach a Docker daemon (`docker`, buildx, compose) from where it
  runs. *no*: do not rely on it.
- **Checked** — the collector compares the first two columns with each runner's own
  configuration, as its host agent reads it, and lists a runner that differs under Drift
  (`./ci-fleet drift`, kind `label_contract`). Docker is checked as the daemon's socket at
  `/var/run/docker.sock` on the runner's machine. A label registered on the forge with no row
  here is listed too (`labels_undocumented`). Nothing else in a row is checked by CI Fleet:
  the last column says where the promise comes from, and several rows cite the plurx
  repository's workflows and roster, which this repository cannot verify.

## Pools

Labels a job chooses to get a kind of work done.

| Label | Runs a job without `container:` | Docker | What it promises | Where that comes from |
|---|---|---|---|---|
| `general` | on the host | yes | The default Linux amd64 pool. No memory or CPU bound of its own: a job that needs one declares `container:` with its own `--memory`/`--cpus` options (plurx uses 7g, swap 14g, 3 CPUs, 4096 pids). | plurx jobs without a container run `docker buildx`, `docker run` and host cargo here; ci-fleet `deploy/overflow/vm/config-general.yml.template` |
| `high-cpu` | on the host | yes | A `general` runner meant for image builds and publishes. Always asked for together with `general`. No core count is declared, so do not size a job by it. | plurx publish jobs (`docker build`, `buildx`, `compose`) without a container |
| `ci-nonvoter-heavy-amd64` | on the host | yes | Heavy Rust and other heavy test lanes on a host that is not a production voter. The pool may span hosts, so publishing jobs use `ci-nonvoter-release-amd64` instead. A job container sees exactly `memory.max` 21474836480, no swap, `cpu.max` 400000 100000, cpuset 0-3 and `pids.max` 4096. | the jobs assert these bounds themselves; `deploy/overflow/vm/config.yml.template`; the non-voter placement is the roster's, not checked here |
| `ci-nonvoter-release-amd64` | on the host | yes | plurx publishing builds (the main and release image publishers' amd64 legs, the media runtime's amd64 leg, the Linux player APT releases) on one fixed build host that is not a production voter, so a release never changes build host with queue order. Exactly one runner carries it. Same bounds as `ci-nonvoter-heavy-amd64`: `memory.max` 21474836480, no swap, `cpu.max` 400000 100000, cpuset 0-3 and `pids.max` 4096. | the jobs assert these bounds themselves; the single carrier (`gha-worker1-plurx-heavy-01`) and the non-voter placement are plurx `validation/runner-fleet.toml`'s, not checked here |
| `ci-nonvoter-compile-amd64` | on the host | yes | Compile lanes with the same bounds as `ci-nonvoter-heavy-amd64`, on a host that is not a production voter. | the jobs assert these bounds themselves; the non-voter placement is the roster's, not checked here |
| `ci-nonvoter-archive-amd64` | on the host | yes | plurx's Rust unit archive build, on an AWS VM the overflow scaler launches for that one job and terminates after it. No home runner carries it. A job container sees exactly `memory.max` 60129542144, no swap, `cpu.max` 1600000 100000, cpuset 0-15 and `pids.max` 8192. | the runner config sets these bounds (`deploy/overflow/vm/config-archive.yml.template`) and the job asserts them; plurx `validation/runner-fleet.toml` `scaler_pools` |
| `ci-nonvoter-store` | on the host | yes | Replicated Store lanes on a non-voter host. Host-exclusive: at most one runner per physical host carries it. | plurx `validation/runner-fleet.toml` `host_exclusive_labels`, applied by the capacity planner |
| `ci-topology` | on the host | yes | Cluster topology lanes. Host-exclusive: at most one runner per physical host carries it. | plurx `validation/runner-fleet.toml` `host_exclusive_labels` |
| `ci-store` | not promised | no | Legacy Store label. Grants nothing: Store workflows ask for `ci-nonvoter-store`. | plurx `validation/runner-fleet.toml` |
| `android-kvm` | on the host | yes | Android emulator lanes: KVM for the emulator, and Docker. | plurx Android jobs run without a container and use `docker`; KVM access is not checked here |
| `unit-memory-16g` | on the host | yes | Unit coverage, which starts its own bounded Docker child with 16 GiB. | plurx `coverage.yml` (`scripts/unit-coverage`) |
| `unit-memory-12g` | on the host | yes | As `unit-memory-16g`, for a 12 GiB child. | carried beside `unit-memory-16g`; no workflow asks for it today |
| `ci-arm64` | on the host | yes | Linux arm64 CI lanes. | plurx matrix jobs use buildx here |
| `release-arm64` | on the host | yes | Linux arm64 release builds. | plurx matrix jobs use buildx here |
| `apple` | on the host | no | macOS host with Xcode and the iOS/tvOS simulators. No Docker. | plurx Apple jobs |
| `mobile-release` | on the host | no | macOS host meant to hold the mobile signing identities for store uploads. No Docker. | plurx `mobile-channels.yml`; the identities are not checked here |
| `ci-fleet-plurx-*` | not promised | no | An ephemeral runner CI Fleet registers for one approved attempt and removes afterwards. It runs the job in the image the attempt's policy names when the guest has Docker, else on the guest. A capped container gets the VM's memory less 2 GiB, and the VM is booted from the job's catalog profile, so that profile is at least the workflow's own container `--memory` plus 2 GiB. | `cifleet/firecracker_guest.py`; the catalog refuses a smaller profile and drift reports one (`catalog_undersized`); plurx `validation/runner-fleet.toml` `ephemeral_jobs` |

## Machine

Facts about the machine. They narrow a pool; alone they promise nothing about tools.

| Label | Runs a job without `container:` | Docker | What it promises | Where that comes from |
|---|---|---|---|---|
| `self-hosted` | not promised | no | Every runner of this fleet. | descriptive |
| `lab` | not promised | no | A machine on the lab network. | descriptive |
| `Linux` | not promised | no | Operating system. | descriptive |
| `macOS` | not promised | no | Operating system. | descriptive |
| `X64` | not promised | no | Architecture. | descriptive |
| `ARM64` | not promised | no | Architecture. | descriptive |
| `ubuntu-24.04` | not promised | no | The runner's own OS release (not a job container's). | descriptive |
| `ubuntu-26.04` | not promised | no | The runner's own OS release (not a job container's). | descriptive |
| `baremetal` | not promised | no | The runner service runs on the physical host. | descriptive |
| `incus` | not promised | no | The runner service runs in an Incus VM on its host. | descriptive |
| `ffmpeg-6` | not promised | no | ffmpeg 6 is installed on the runner's machine. | descriptive; not checked |
| `xcode-27` | not promised | no | Xcode 27 is the selected Xcode. | descriptive; not checked |
| `xcode-27.2` | not promised | no | Xcode 27.2 is the selected Xcode. | descriptive; not checked |
| `primary` | not promised | no | The Apple runner that normally takes Apple jobs; a standby takes over when it is unhealthy. | plurx `docs/ci/APPLE-RUNNER-FAILOVER.md` |

## Reserved

Not for workflows.

| Label | Runs a job without `container:` | Docker | What it promises | Where that comes from |
|---|---|---|---|---|
| `maintenance-*` | not promised | no | Parks a runner out of every pool while its host is under maintenance. | plurx `validation/runner-fleet.toml` |
| `async-proof-owned` | not promised | no | Held for one effort's own runs. | descriptive; not verified |
| `ci-fleet-qualification-*` | not promised | no | CI Fleet's own recovery qualification runner; the suffix is the qualified commit. | descriptive; not verified |
