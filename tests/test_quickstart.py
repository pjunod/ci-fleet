"""Verify the public demo and CLI without a live forge or operator settings."""
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import unittest
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]


class QuickStart(unittest.TestCase):
    def test_fresh_demo(self):
        with tempfile.TemporaryDirectory(prefix="fleet demo ") as folder:
            env = {"HOME": folder, "PATH": os.environ["PATH"], "TMPDIR": folder,
                   "CI_FLEET_CLI_CONFIG": str(Path(folder) / "empty.json"),
                   "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "127.0.0.1"}
            server = subprocess.Popen([sys.executable, "-S", "tests/coordination_fixture.py",
                                       "--scenario", "renderings", "--port", "0"],
                                      cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(server.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(25), "demo startup timed out")
                line = server.stdout.readline()
                self.assertRegex(line, r"^renderings fixture at http://127[.]0[.]0[.]1:[0-9]+ ")
                url = env["CI_FLEET_URL"] = line.split()[3]
                with build_opener(ProxyHandler({})).open(url + "/", timeout=10) as page:
                    self.assertIn("text/html", page.headers["Content-Type"])
                for args in (["why", "--pr", "1340"], ["status"], ["prs"]):
                    result = subprocess.run([str(ROOT / "ci-fleet"), *args], cwd=folder, env=env,
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(result.stdout.strip())
                    if args[0] == "why":
                        self.assertIn("OFFLINE ONLY", result.stdout)
                        self.assertIn("store-01", result.stdout)
                        self.assertIn("BLOCKED", result.stdout)
            finally:
                if server.poll() is None:
                    server.send_signal(signal.SIGINT)
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
                server.stdout.close()


if __name__ == "__main__":
    unittest.main()
