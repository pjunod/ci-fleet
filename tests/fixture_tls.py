"""An HTTPS listener for the fixtures, under a local certificate authority.

The collector serves operators over TLS on its own listener (``operator_https``); off the LAN that
is the only way in (docs/mobile/ACCESS.md). ``listen`` gives a fixture the same thing: the
collector's own TLS server (``cifleet.collector.make_server``) beside the plain loopback one, with a
certificate for this machine issued by an authority kept in a folder. A client trusts that
authority, not the certificate:

    xcrun simctl keychain booted add-root-cert <folder>/ca.pem      # an iOS Simulator
    adb push <folder>/ca.pem /sdcard/Download/                       # an Android emulator, then install
                                                                     # it under Settings as a CA certificate

The authority is made once and kept, so a device that trusts it keeps doing so; the server
certificate is issued again at each start. Nothing here is a production certificate: the folder
belongs under a test's temporary directory or the developer's scratch space.
"""
from __future__ import annotations

import ipaddress
import subprocess
from pathlib import Path
from threading import Thread

from cifleet.collector import make_server

# This machine as a simulator (localhost, 127.0.0.1) and an Android emulator (10.0.2.2) reach it.
LOCAL_NAMES = ("localhost", "127.0.0.1", "::1", "10.0.2.2")


def _openssl(*arguments):
    subprocess.run(["openssl", *arguments], check=True, capture_output=True, timeout=20)


def issue(folder, names=()) -> dict:
    """The authority (made if the folder has none) and a fresh server certificate for ``LOCAL_NAMES`` and
    ``names``. Returns the collector's TLS configuration for it; the authority is ``folder/ca.pem``."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    ca, ca_key = folder / "ca.pem", folder / "ca.key"
    if not (ca.exists() and ca_key.exists()):
        config = folder / "ca.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                          "[dn]\nCN=ci-fleet fixture CA (local tests only)\n"
                          "[ext]\nbasicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n"
                          "subjectKeyIdentifier=hash\n")
        _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                 "-days", "825", "-config", str(config), "-keyout", str(ca_key), "-out", str(ca))
        config.unlink()
        ca_key.chmod(0o600)
        ca.chmod(0o644)
    names = list(dict.fromkeys((*LOCAL_NAMES, *names)))
    alt = []
    for name in names:
        try:
            alt.append(f"IP:{ipaddress.ip_address(name)}")
        except ValueError:
            alt.append(f"DNS:{name}")
    key, request, certificate, extensions = (folder / name for name in ("server.key", "server.csr", "server.pem", "server.ext"))
    extensions.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                          "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
                          "subjectAltName=" + ",".join(alt) + "\n")
    _openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-subj", "/CN=" + names[0], "-keyout", str(key), "-out", str(request))
    # 365 days: Apple's platforms refuse a longer-lived server certificate even under a local authority.
    _openssl("x509", "-req", "-in", str(request), "-CA", str(ca), "-CAkey", str(ca_key), "-CAcreateserial",
             "-days", "365", "-sha256", "-extfile", str(extensions), "-out", str(certificate))
    request.unlink()
    extensions.unlink()
    key.chmod(0o600)
    certificate.chmod(0o644)
    return {"certificate_file": str(certificate), "private_key_file": str(key), "client_url": f"https://{names[0]}"}


def listen(collector, handler, folder, *, port=0, names=()):
    """Serve ``handler`` over TLS on loopback. Returns the server and its ``https://localhost:<port>`` origin."""
    server = make_server(collector, f"127.0.0.1:{port}", tls_config=issue(folder, names), handler=handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"https://localhost:{server.server_address[1]}"
