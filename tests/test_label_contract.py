"""The label matrix, the agent's reading of a runner's labels, and the drift finding that compares them."""

from pathlib import Path
import json
import tempfile
import unittest

from cifleet import agent as agent_module, fleet, label_contract, runner_config


def inputs(**overrides):
    return fleet.Inputs(now=1700000000, queue=[], runs={}, run_jobs={}, workflows=[], roster=None, **overrides)


def runner(name, labels):
    return {"id": 1 if name.endswith("general-01") else 2, "name": name, "uuid": name,
            "status": "idle", "version": "v1", "labels": ["self-hosted", "Linux", "X64", "lab", *labels]}


ROOT = Path(__file__).resolve().parents[1]

# The shape of gha-worker8-ubuntu-general-01 on 2026-11-26 (task 42066): `general` mapped to an image,
# so a job that declared no container ran inside it and found no Docker socket.
CONTAINER_GENERAL = """log:
  level: info
runner:
  file: .runner
  capacity: 1
  labels:
    - "self-hosted:host"
    - "general:docker://127.0.0.1:3000/example/api-ci:latest"  # image
    - lab
  shutdown_timeout: 3h
container:
  network: bridge
  docker_host: "-"
"""
# The label lines of /etc/plurx-brix-ci/config.yml on brix1 and worker8, as read on 2026-11-27.
BRIX = """runner:
  file: /var/lib/plurx-ci/runner/no-legacy-registration
  capacity: 1
  envs:
    CARGO_BUILD_JOBS: "1"
  labels:
    - self-hosted:docker://127.0.0.1:3000/example/api-ci@sha256:6a989b4d92f55b29befa9eae08f9cd59940b3067d771629549ebf5ab1f4d433d
    - general:docker://127.0.0.1:3000/example/api-ci@sha256:6a989b4d92f55b29befa9eae08f9cd59940b3067d771629549ebf5ab1f4d433d
cache:
container:
  network: bridge
  docker_host: "-"
"""
HOST_GENERAL = CONTAINER_GENERAL.replace("general:docker://127.0.0.1:3000/example/api-ci:latest", "general:host")
EXEC = "{ path=/usr/local/bin/forgejo-runner ; argv[]=/usr/local/bin/forgejo-runner daemon -c %s ; ignore_errors=no }"


class LabelParsingCase(unittest.TestCase):
    def test_scheme_of_each_configured_label(self):
        found = runner_config.execution(CONTAINER_GENERAL, [])
        self.assertEqual(found, {"labels": {"self-hosted": "host", "general": "docker", "lab": "docker"},
                                 "source": "config"})

    def test_a_bare_label_is_a_docker_label(self):
        self.assertEqual(runner_config.label_backend("ubuntu-latest"), ("ubuntu-latest", "docker"))
        self.assertEqual(runner_config.label_backend("x:lxc://debian:bookworm"), ("x", "lxc"))
        self.assertEqual(runner_config.label_backend("x:docker://img:1?platform=linux/arm64"), ("x", "docker"))

    def test_flow_list_and_a_sequence_at_the_key_indent(self):
        self.assertEqual(runner_config.configured_labels("runner:\n  labels: ['a:host', \"b\"]\n"), ["a:host", "b"])
        self.assertEqual(runner_config.configured_labels("runner:\n  labels:\n  - a:host\n  - b:host\n  capacity: 1\n"),
                         ["a:host", "b:host"])

    def test_a_connection_s_labels_win_over_runner_labels(self):
        text = "server:\n  connections:\n    forge:\n      uuid: abc\n      labels:\n        - macOS:host\nrunner:\n  labels:\n    - z:host\n"
        self.assertEqual(runner_config.configured_labels(text), ["macOS:host"])

    def test_empty_config_labels_fall_back_to_the_registration(self):
        found = runner_config.execution("runner:\n  labels: []\n", ["general:host", 7])
        self.assertEqual(found, {"labels": {"general": "host"}, "source": "registration"})
        self.assertIsNone(runner_config.execution(None, []))

    def test_labels_of_another_block_or_a_nested_key_are_not_the_runner_s(self):
        self.assertEqual(runner_config.configured_labels("cache:\n  labels:\n    - x:host\n"), [])
        nested = "runner:\n  envs:\n    labels: nope\n  labels:\n    - a:host\n"
        self.assertEqual(runner_config.configured_labels(nested), ["a:host"])

    def test_a_flow_list_over_several_lines_and_a_quoted_hash(self):
        self.assertEqual(runner_config.configured_labels("runner:\n  labels: [\n    a:host,\n    b:host\n  ]\n  capacity: 1\n"),
                         ["a:host", "b:host"])
        self.assertEqual(runner_config.configured_labels("runner:\n  labels:\n    - 'a:docker://img#x'  # why\n"),
                         ["a:docker://img#x"])

    def test_an_image_pinned_by_digest_is_read(self):
        found = runner_config.execution(BRIX, [])
        self.assertEqual(found, {"labels": {"self-hosted": "docker", "general": "docker"}, "source": "config"})
        self.assertIn("general is configured with scheme docker",
                      label_contract.breaches(["self-hosted", "general"], found)[0])

    def test_a_layout_not_read_for_certain_is_unknown_not_guessed(self):
        for text in ("runner: {labels: [a:host]}\n",
                     "runner:\n  labels: &shared\n    - a:host\n",
                     "runner:\n  labels:\n    - &x a:host\n",
                     "runner:\n  labels:\n    - name: a\n",
                     "runner:\n  labels:\n    - a:\n    - b:host\n",
                     "runner:\n  labels: [a:host,\n",
                     "server:\n  connections:\n    one:\n      labels: [a:host]\n    two:\n      labels: [a:docker://i]\n"):
            self.assertIsNone(runner_config.configured_labels(text), text)
            self.assertIsNone(runner_config.execution(text, ["a:host"]), text)

    def test_crlf_tabs_and_document_markers(self):
        self.assertEqual(runner_config.configured_labels("---\r\nrunner:\r\n  labels:\r\n    - a:host\t# c\r\n"), ["a:host"])


class AgentExecutionCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.work = Path(self.folder.name)
        self.config = self.work / "config.yml"
        self.calls = 0

    def execute(self, *args, **_):
        if args[:2] == ("systemctl", "show") and "ExecStart" in args:
            self.calls += 1
            return "ExecStart=%s\nWorkingDirectory=%s\n" % (EXEC % self.config, self.work)
        return "active\n" if args[:2] == ("systemctl", "show") else ""

    def agent(self, **extra):
        instance = agent_module.Agent({"agent": "h", "runners": [], **extra}, execute=self.execute, root=self.work)
        instance.is_mac = False
        instance.paused_dir = self.work / "paused"
        instance.state_dir = self.work
        return instance

    def test_systemd_runner_reports_its_label_schemes(self):
        self.config.write_text(CONTAINER_GENERAL)
        found = self.agent()._execution({"name": "r", "kind": "systemd", "unit": "forgejo-runner-r.service"})
        self.assertEqual(found["labels"]["general"], "docker")
        self.assertEqual(found["source"], "config")
        self.assertIn(found["docker"], (True, False))

    def test_registration_labels_are_used_when_the_config_names_none(self):
        self.config.write_text("runner:\n  capacity: 1\n")
        (self.work / ".runner").write_text(json.dumps({"name": "r", "uuid": "u", "labels": ["general:host"]}))
        found = self.agent()._execution({"name": "r", "kind": "systemd", "unit": "forgejo-runner-r.service"})
        self.assertEqual((found["labels"], found["source"]), ({"general": "host"}, "registration"))

    def test_the_configuration_is_read_once_per_period_and_a_vm_runner_is_left_to_its_guest(self):
        self.config.write_text(HOST_GENERAL)
        instance = self.agent()
        row = {"name": "r", "kind": "systemd", "unit": "forgejo-runner-r.service"}
        instance._execution(row)
        instance._execution(row)
        self.assertEqual(self.calls, 1)
        self.assertIsNone(instance._execution({"name": "vm", "kind": "incus", "vm": "vm"}))

    def test_a_named_config_that_cannot_be_read_is_not_replaced_by_the_registration(self):
        (self.work / ".runner").write_text(json.dumps({"name": "r", "uuid": "u", "labels": ["general:host"]}))
        row = {"name": "r", "kind": "systemd", "unit": "forgejo-runner-r.service"}
        self.config.write_text("x" * (agent_module.EXECUTION_BYTES + 1))
        self.assertIsNone(self.agent()._execution(row))
        self.config.unlink()
        self.assertIsNone(self.agent()._execution(row))
        self.config = Path("${CONFIG}")  # a path the agent cannot resolve
        self.assertIsNone(self.agent()._execution(row))

    def test_a_failed_read_is_retried_sooner_than_a_good_one(self):
        row = {"name": "r", "kind": "systemd", "unit": "forgejo-runner-r.service"}
        instance = self.agent()
        self.assertIsNone(instance._execution(row))  # no config file yet
        self.config.write_text(HOST_GENERAL)
        at, found = instance.executions["r"]
        instance.executions["r"] = (at - agent_module.EXECUTION_RETRY - 1, found)
        self.assertEqual(instance._execution(row)["labels"]["general"], "host")

    def test_runner_report_carries_it_and_a_guest_keeps_it(self):
        self.config.write_text(HOST_GENERAL)
        row = {"name": "r", "kind": "systemd", "unit": "forgejo-runner-r.service"}
        report = self.agent(role="guest").runner_report(row)
        self.assertEqual(report["execution"]["labels"]["general"], "host")


class MatrixCase(unittest.TestCase):
    def test_the_document_is_the_rendered_table(self):
        self.assertEqual((ROOT / "docs" / "RUNNER_LABELS.md").read_text(), label_contract.render(),
                         "run: python3 -m cifleet.label_contract > docs/RUNNER_LABELS.md")

    def test_rows_are_unique_and_complete(self):
        names = [row.name for row in label_contract.LABELS]
        self.assertEqual(len(names), len(set(names)))
        for row in label_contract.LABELS:
            self.assertIn(row.runs, (label_contract.HOST, label_contract.ANY))
            self.assertTrue(row.promise and row.basis and "|" not in row.promise + row.basis, row.name)
            self.assertFalse(row.docker and row.runs != label_contract.HOST, row.name)

    def test_a_prefix_row_covers_its_family_only(self):
        self.assertEqual(label_contract.find("ci-fleet-plurx-markers-v1").name, "ci-fleet-plurx-*")
        self.assertIsNone(label_contract.find("ci-fleet"))
        self.assertIsNone(label_contract.find("generalx"))

    def test_general_in_a_container_is_a_breach_and_on_the_host_is_not(self):
        labels = ["self-hosted", "Linux", "X64", "lab", "general"]
        self.assertEqual(label_contract.breaches(labels, runner_config.execution(HOST_GENERAL, [])), [])
        found = label_contract.breaches(labels, runner_config.execution(CONTAINER_GENERAL, []))
        self.assertEqual(len(found), 1)
        self.assertIn("general is configured with scheme docker", found[0])

    def test_a_promised_docker_that_is_absent_is_a_breach_only_when_measured(self):
        execution = {"labels": {"general": "host"}, "docker": False}
        self.assertIn("no Docker daemon socket", label_contract.breaches(["general"], execution)[0])
        self.assertEqual(label_contract.breaches(["general"], {"labels": {"general": "host"}}), [])
        self.assertEqual(label_contract.breaches(["apple"], {"labels": {"apple": "host"}, "docker": False}), [])

    def test_no_report_or_a_malformed_one_is_not_a_breach(self):
        for execution in (None, {}, {"labels": []}, {"labels": {"general": 7}}, "docker"):
            self.assertEqual(label_contract.breaches(["general"], execution), [])


class DriftCase(unittest.TestCase):
    def drift(self, execution):
        agents = {"worker8": {"agent": "worker8", "role": "host", "runners": [
            {"name": "gha-worker8-ubuntu-general-01", "kind": "systemd", "execution": execution}]}}
        registered = [runner("gha-worker8-ubuntu-general-01", ["general"]),
                      runner("gha-worker8-odd-01", ["never-documented"])]
        return {finding["kind"]: finding for finding in fleet.build(inputs(runners=registered, agents=agents))["drift"]}

    def test_a_runner_that_executes_general_in_a_container_is_listed(self):
        found = self.drift(runner_config.execution(CONTAINER_GENERAL, []))
        self.assertEqual(found["label_contract"]["severity"], "warn")
        self.assertEqual(len(found["label_contract"]["runners"]), 1)
        self.assertTrue(found["label_contract"]["runners"][0].startswith("gha-worker8-ubuntu-general-01: general is configured"))

    def test_a_conforming_runner_and_one_without_a_report_are_not(self):
        self.assertNotIn("label_contract", self.drift(runner_config.execution(HOST_GENERAL, [])))
        self.assertNotIn("label_contract", self.drift(None))

    def test_a_registered_label_without_a_row_is_listed_once(self):
        found = self.drift(None)["labels_undocumented"]
        self.assertEqual((found["severity"], found["labels"]), ("info", ["never-documented"]))

    def test_a_guest_s_reading_reaches_the_row_beside_its_host_s_report(self):
        execution = runner_config.execution(CONTAINER_GENERAL, [])
        agents = {"host": {"agent": "host", "role": "host", "runners": [{"name": "gha-worker8-ubuntu-general-01", "kind": "incus"}]},
                  "guest": {"agent": "guest", "role": "guest", "runners": [
                      {"name": "gha-worker8-ubuntu-general-01", "kind": "systemd", "execution": execution}]}}
        snapshot = fleet.build(inputs(runners=[runner("gha-worker8-ubuntu-general-01", ["general"])], agents=agents))
        self.assertEqual(snapshot["runners"][0]["execution"], execution)
        self.assertIn("label_contract", {finding["kind"] for finding in snapshot["drift"]})

    def test_every_label_registered_on_2026_11_27_has_a_row(self):
        live = ("ARM64 Linux X64 android-kvm apple async-proof-owned baremetal ci-arm64 ci-fleet-qualification-7c93972 "
                "ci-nonvoter-compile-amd64 ci-nonvoter-heavy-amd64 ci-nonvoter-store ci-store ci-topology ffmpeg-6 general "
                "high-cpu incus lab macOS maintenance-host1-exclusive mobile-release primary release-arm64 self-hosted "
                "ubuntu-24.04 ubuntu-26.04 unit-memory-12g unit-memory-16g xcode-27 xcode-27.2").split()
        self.assertEqual(label_contract.undocumented(live), [])


if __name__ == "__main__":
    unittest.main()
