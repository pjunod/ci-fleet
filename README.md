# ci-fleet

Find out why a Forgejo Actions job is waiting. The collector compares each job’s labels with the registered runners, then checks what the machines are doing. You can see whether every eligible runner is busy, the only matching runner is offline, or no runner matches at all.

Use the web console for a fleet-wide view and the CLI for a single pull request. Forgejo still schedules the jobs.

## Try it locally

You need Python 3.11 or later and Git. The demo serves the real console with simulated runners and jobs on loopback. It needs no Forgejo account, tokens or Python packages.

```sh
git clone https://github.com/pjunod/ci-fleet.git
cd ci-fleet
python3 tests/coordination_fixture.py --scenario renderings
```

Open [127.0.0.1:8791](http://127.0.0.1:8791). In another terminal, from the same checkout, run

```sh
export CI_FLEET_URL=http://127.0.0.1:8791
./ci-fleet why --pr 1340
./ci-fleet status
./ci-fleet prs
```

The `store-integration` job has one eligible runner, `store-01`, and its VM is stopped. The merge gate is waiting on that job. Adding another general-purpose runner would leave both jobs waiting.

Stop the demo with Ctrl-C. Its state is temporary. Unset `CI_FLEET_URL` before switching to another collector.

## Connect your own fleet

Start with the [installation guide](docs/INSTALL.md) and the [example collector configuration](deploy/collector.example.json). For a read-only first look at a forge from your workstation, use direct mode with your own configuration.

```sh
cp ci-fleet.fleet.example.json ci-fleet.fleet.json
# Edit forge_url, org, repo and token_file before continuing.
./ci-fleet status --direct
```

Use an HTTPS Forgejo endpoint and keep the token in a private file outside the checkout. The sample file contains a path to the token. The CLI also accepts the `FORGEJO_TOKEN` environment variable.

| Component | What it does |
| --- | --- |
| `ci-fleetd` | Polls Forgejo and keeps job history, queue state and host reports in SQLite. |
| `ci-fleet-agent` | Reports load, disk and runner status on each host. Can perform configured controls. |
| `ci-fleet` | Explains waits and failures, lists pull requests and lets operators and agents coordinate host use. |
| `ui/` | Serves the browser console from the collector. |
| `mobile/` | Contains Android and iOS clients and shared API fixtures. |

## Working with coding agents

Use `./ci-fleet brief` to see current reservations and capacity. With a configured collector, humans and agents can claim a host before starting a build. Run `./ci-fleet claim --help` for the options. The `mcp` command provides a local integration for agent clients.

## Scope

See the [operations notes](docs/OPERATIONS.md) for permissions, reservations and optional services. The core collector, CLI and demo use the Python standard library. Live operation requires Forgejo Actions. Advanced modules for VM provisioning, cloud overflow, artifact storage and merge lanes require site-specific infrastructure and policy. The [runner label table](docs/RUNNER_LABELS.md) describes the conventions used by the built-in checks. It is an example for operators adapting them to their own fleet.

The Android project includes a Gradle wrapper. For iOS, run XcodeGen in `mobile/ios` and choose your signing team in Xcode. Bring your own credentials for any push notification services.

## Development

Run `python3 tests/test_quickstart.py` to exercise the public demo from two separate processes. For installer tests use `python3 -m unittest discover -s tests -p test_install.py`. Include a small synthetic fixture with changes to queue classification. Keep production snapshots, credentials and host inventories out of contributions.

[Apache License 2.0](LICENSE)
