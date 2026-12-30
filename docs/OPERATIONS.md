# Operating the collector

Use the [installation guide](INSTALL.md) to provision the collector and the [runner label table](RUNNER_LABELS.md) to understand matching. Use a separate test organization before enabling controls on a production runner.

## Jobs and pull requests

- `./ci-fleet status` lists waits and alerts. Use `./ci-fleet why --repo owner/name --pr 42` for a single pull request. Pull request numbers are local to the repository.
- `./ci-fleet prs` shows checks and merge readiness. A missing runner label requires a change to the workflow or the runner pool. A stopped runner needs an operator.
- `./ci-fleet drift --json` compares configured expectations with observations. The roster check is site-specific. Verify your workflow and runner labels locally.

## Coordination

The collector combines Forgejo job status with host reports. Run `./ci-fleet brief` before asking for a machine. Consult `./ci-fleet claim request --help` for resource and duration arguments and `./ci-fleet claim --help` for release commands. Reservations help cooperating operators avoid collisions. Forgejo retains control of scheduling.

## Access and controls

The host agent can run privileged operations. Keep its token accessible only to the service account. Local control requests on trusted networks can change runners and cancel jobs. Never publish the collector directly to the Internet. Use a separate test fleet to review permissions, TLS and rollback procedures. The SSH management options change authorization on the machine. Leave them unset for monitoring. Keep an independent administrative session available when making changes to SSH.

## Optional integrations

The public distribution includes the runtime modules for release reporting, notifications, Firecracker and cloud capacity. Deployment of these components depends on your own infrastructure. It does not include production service definitions for external dependencies, credentials, image builds, or cloud account policy. Do not reuse example names or budgets as deployment defaults. Before enabling provisioning, review the source, billing limits, cleanup policy and trusted image inputs. The artifact inventory requires an explicit `CI_FLEET_ARTIFACT_BUCKET` and optionally `CI_FLEET_ARTIFACT_REGION`.

Use `./ci-fleet operations --help` for the operator inbox and `./ci-fleet journal --help` for past actions. Confirm the configured operator and target host before any action. If a collector fails, existing Forgejo jobs can continue. Restore the service and verify host reports before using controls again.
