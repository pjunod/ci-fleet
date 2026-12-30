# Run ci-fleet on your own infrastructure

For a first look, use the [local demo](../README.md#try-it-locally). No service installation is required.

## Plan the deployment

Choose a Linux collector with Python 3.11+, systemd with credential support and access to your Forgejo API. Use a Forgejo token with the permissions needed to list your organization’s runners, jobs and repositories. Some runner endpoints require an organization owner. Protect the token as an administrative credential. An optional agent on each runner host reports machine activity. Linux agents can control host services and run with elevated privileges.

Treat the collector as an administrative service. Keep it on loopback or an isolated management network. Restrict inbound connections before exposing a listener. For agents on other machines use a trusted encrypted transport. Keep control networks narrow. Local processes on an allowed host can have administrative access.

## Start with a loopback collector

1. Review [collector.example.json](../deploy/collector.example.json). Copy it outside the checkout. Set `forge_url` to the Forgejo base URL reachable from the collector, `forge_public_url` to its browser URL, `org` to your organization and `repo` to one of its repositories in `owner/name` form. The default `repos` value discovers repositories with Actions enabled. To restrict that scope use a list of full repository names. The home repository is always included.
2. Put the Forgejo token in an owner-readable file outside Git. Review [the installer](../deploy/install) and [service definition](../deploy/ci-fleetd.service). On the collector run the following with your own file paths.

```sh
sudo deploy/install collector --forge-token-file /secure/forge.token /secure/collector.json
systemctl status ci-fleetd
curl -fsS http://127.0.0.1:8790/healthz
CI_FLEET_URL=http://127.0.0.1:8790 ./ci-fleet status
```

The service uses systemd credentials under `/etc/ci-fleet` and keeps its database in `/var/lib/ci-fleet`. On first install it creates a separate agent token. Keep both tokens private. For remote viewing, use an SSH tunnel from a trusted operator machine to the loopback port.

## Add runner hosts

For Linux hosts, the SSH installer expects Python, Bash and noninteractive sudo. Check SSH host keys before use. The check mode uploads a temporary copy of the runtime and reports discovery results without installing services.

```sh
deploy/fleet-install --check --collector admin@forge-host admin@runner-1
```

Review all host results. Configure a private listener reachable by the runners before installing remote agents. For collector TLS, provision the certificate and key at `/etc/ci-fleet/tls.crt` and `/etc/ci-fleet/tls.key`, merge the [TLS example](../deploy/collector-tls.example.json) into your collector JSON and set `listen` to a protected interface. Set `client_url` to the collector’s HTTPS address. The runners must trust its certificate. Reapply the collector configuration using `deploy/install collector` and the updated JSON file.

```sh
deploy/fleet-install --collector admin@forge-host \
  --collector-url https://fleet.example.org:8790 admin@runner-1
```

Replace both example hosts. This installs the agent and may also install guest agents in running Incus runner VMs. Inspect the agent discovery result first. Operator SSH access management is separate and requires explicit access options. For a local agent, see [agent.example.json](../deploy/agent.example.json) and the usage at the top of `deploy/install`.

## Troubleshooting and updates

- Check `journalctl -u ci-fleetd` on the collector and `journalctl -u ci-fleet-agent` on Linux runners.
- If no runners appear, check organization permissions and the API URL. If a job has no eligible runner, compare its required labels with the labels on the registered runners.
- Back up the configuration and SQLite state before upgrading. Re-running the installer without a replacement configuration preserves the existing configuration. Stop the corresponding systemd service before reverting a deployment.
- Cloud capacity and artifact management are optional. No cloud resources are required for queue diagnostics. Keep infrastructure-specific configuration and credentials outside the checkout.
