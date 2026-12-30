"""The fixture over TLS: what the mobile apps are run against for the off-LAN path (docs/mobile/ACCESS.md)."""
import json
import shutil
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import fixture_tls
from cifleet.transport import client_context
from renderings_scenario import Renderings


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL unavailable")
class FixtureTLS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.fixture = Renderings()
        cls.addClassCleanup(cls.fixture.close)
        cls.origin = cls.fixture.serve_tls(cls.folder.name, names=["fleet.example.ts.net"])
        cls.ca = str(Path(cls.folder.name) / "ca.pem")

    def open(self, url, *, ca=None, token=None, body=None):
        context = client_context(ca) if ca else ssl.create_default_context()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
        request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": "token " + token} if token else {})
        with opener.open(request, timeout=5) as response:
            return json.load(response)

    def test_reads_and_a_signed_in_write_arrive_over_tls_under_the_local_authority(self):
        self.assertIn("counts", self.open(self.origin + "/api/attention", ca=self.ca))
        who = self.open(self.origin + "/api/whoami", ca=self.ca, token="fixture", body={})
        self.assertEqual((who["login"], who["can_write"], who["address"]), ("sam", True, "127.0.0.1"))
        # The same collector still answers on its plain loopback listener.
        with urllib.request.urlopen(self.fixture.base + "/api/attention", timeout=5) as response:
            self.assertEqual(response.status, 200)

    def test_a_client_that_does_not_trust_the_authority_is_not_served(self):
        with self.assertRaises(urllib.error.URLError) as caught:
            self.open(self.origin + "/api/attention")
        self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)

    def test_the_certificate_names_this_machine_the_emulator_host_and_what_was_asked(self):
        port = self.origin.rsplit(":", 1)[1]
        self.assertIn("counts", self.open(f"https://127.0.0.1:{port}/api/attention", ca=self.ca))
        certificate = ssl._ssl._test_decode_cert(str(Path(self.folder.name) / "server.pem"))
        names = {value for _, value in certificate["subjectAltName"]}
        self.assertLessEqual({"localhost", "127.0.0.1", "10.0.2.2", "fleet.example.ts.net"}, names)

    def test_the_authority_is_kept_and_the_server_certificate_issued_again(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            fixture_tls.issue(folder)
            authority, server = (folder / "ca.pem").read_bytes(), (folder / "server.pem").read_bytes()
            fixture_tls.issue(folder)
            self.assertEqual((folder / "ca.pem").read_bytes(), authority)
            self.assertNotEqual((folder / "server.pem").read_bytes(), server)
            self.assertEqual(sorted(path.name for path in folder.iterdir()),
                             ["ca.key", "ca.pem", "ca.srl", "server.key", "server.pem"])


if __name__ == "__main__":
    unittest.main()
