"""Real local TLS handshakes; no Forgejo, host, runner or external network."""
import json
import contextlib
import io
import runpy
from unittest.mock import patch
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request

from cifleet.collector import make_server
from cifleet.transport import client_context,server_context


@unittest.skipUnless(shutil.which('openssl'),'OpenSSL unavailable')
class TLSCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder=tempfile.TemporaryDirectory();cls.addClassCleanup(cls.folder.cleanup);cls.root=Path(cls.folder.name)
        def cert(name,cn):
            key=cls.root/(name+'.key');crt=cls.root/(name+'.crt')
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN='+cn,
                '-addext','subjectAltName=DNS:'+cn,'-keyout',str(key),'-out',str(crt)],check=True,capture_output=True,timeout=10)
            key.chmod(0o600);return key,crt
        cls.key,cls.cert=cert('valid','localhost');cls.other_key,cls.other_cert=cert('other','unrelated.local')
        cls.expired=cls.root/'expired.crt'
        csr=cls.root/'expired.csr';index=cls.root/'index';serial=cls.root/'serial';cnf=cls.root/'ca.cnf'
        index.write_text('');serial.write_text('01\n')
        cnf.write_text('[ca]\ndefault_ca=local\n[local]\ndatabase='+str(index)+'\nserial='+str(serial)+'\nnew_certs_dir='+str(cls.root)+'\ndefault_md=sha256\npolicy=names\nx509_extensions=ext\n[names]\ncommonName=supplied\n[ext]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:TRUE\n')
        subprocess.run(['openssl','x509','-x509toreq','-in',str(cls.cert),'-signkey',str(cls.key),'-out',str(csr)],check=True,capture_output=True,timeout=10)
        subprocess.run(['openssl','ca','-batch','-selfsign','-config',str(cnf),'-keyfile',str(cls.key),'-in',str(csr),
            '-startdate','20000101000000Z','-enddate','20000102000000Z','-out',str(cls.expired)],check=True,capture_output=True,timeout=10)

    @classmethod
    def tearDownClass(cls):cls.folder.cleanup()

    def config(self,certificate=None):
        return {'certificate_file':str(certificate or self.cert),'private_key_file':str(self.key),'client_url':'https://localhost:8790'}

    def serve(self,certificate=None):
        summary={'schema_version':1,'total':0,'observation_id':'fixture','observation_stale':False,'coverage':{'complete':True},
            'pending_journal_events':0,'incidents':[],'truncated':False,'sources':{},'storage':{'available':True},
            'aggregates':{'impact':{},'actions':[]},'journal_complete':True}
        collector=SimpleNamespace(config={'tls':self.config(certificate)},recovery=SimpleNamespace(resources=lambda:{'schema_version':1,'resources':[]}),
            operations_read=lambda *args:summary,snapshot={'generated':0},clock=lambda:0,fresh=lambda:True,
            forge_ok=True,forge_error=None,operations_health=lambda:{'available':True})
        server=make_server(collector,'127.0.0.1:0');thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def close():server.shutdown();server.server_close();thread.join()
        self.addCleanup(close);return server

    def opener(self,ca):return urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=client_context(str(ca))))

    def test_verified_private_ca_succeeds_and_slow_handshake_does_not_block_accept(self):
        server=self.serve();slow=socket.create_connection(('127.0.0.1',server.server_port),timeout=1);self.addCleanup(slow.close)
        with self.opener(self.cert).open('https://localhost:'+str(server.server_port)+'/api/recovery/resources',timeout=2) as response:
            self.assertEqual(json.loads(response.read())['resources'],[])

    def test_wrong_ca_hostname_and_expired_certificate_are_rejected(self):
        server=self.serve()
        for ca,host in ((self.other_cert,'localhost'),(self.cert,'127.0.0.1')):
            with self.subTest(host=host,ca=ca),self.assertRaises(urllib.error.URLError):
                self.opener(ca).open('https://'+host+':'+str(server.server_port)+'/api/recovery/resources',timeout=2)
        expired=self.serve(self.expired)
        with self.assertRaises(urllib.error.URLError):
            self.opener(self.expired).open('https://localhost:'+str(expired.server_port)+'/api/recovery/resources',timeout=2)

    def test_existing_operations_cli_and_compatibility_check_use_private_ca(self):
        from cifleet.operations_check import probe
        server=self.serve();base='https://localhost:'+str(server.server_port)
        namespace=runpy.run_path(str(Path(__file__).resolve().parents[1]/'ci-fleet'))
        main=namespace['operations_main'];out=io.StringIO()
        with patch.dict(main.__globals__,load_config=lambda:{'collector':base,'collector_ca_file':str(self.cert)}),contextlib.redirect_stdout(out):
            self.assertEqual(main(['operations','--json']),0)
        self.assertTrue(json.loads(out.getvalue())['coverage']['complete'])
        self.assertTrue(probe(base,ca_file=str(self.cert))['healthy'])
        self.assertFalse(probe(base,ca_file=str(self.other_cert))['healthy'])

    def test_installer_tls_dropin_converges_but_preserves_custom_content(self):
        from cifleet.transport import sync_tls_dropin
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'unit.d'/'tls.conf'
            template=Path(__file__).resolve().parents[1]/'deploy/ci-fleetd-tls.conf.example'
            sync_tls_dropin(target,template,True);self.assertFalse(target.exists())
            sync_tls_dropin(target,template,True,apply=True);self.assertEqual(target.read_bytes(),template.read_bytes())
            sync_tls_dropin(target,template,False);self.assertTrue(target.exists())
            sync_tls_dropin(target,template,False,apply=True);self.assertFalse(target.exists())
            target.write_text('[Service]\n# operator custom content\n')
            for enabled in (False,True):
                with self.assertRaises(ValueError):sync_tls_dropin(target,template,enabled)
                with self.assertRaises(ValueError):sync_tls_dropin(target,template,enabled,apply=True)
            self.assertIn('operator custom content',target.read_text())

    def test_installer_tls_template_unpacked_by_another_user_is_accepted(self):
        # Remote installs unpack the bundle as the SSH user and run it with sudo, so the
        # template is not root-owned and may carry the unpacking user's umask.
        from cifleet.transport import sync_tls_dropin
        source=Path(__file__).resolve().parents[1]/'deploy/ci-fleetd-tls.conf.example'
        with tempfile.TemporaryDirectory() as folder:
            template=Path(folder)/'bundle'/'ci-fleetd-tls.conf.example';template.parent.mkdir()
            template.write_bytes(source.read_bytes());template.chmod(0o664)
            target=Path(folder)/'unit.d'/'tls.conf'
            sync_tls_dropin(target,template,True,apply=True);self.assertEqual(target.read_bytes(),source.read_bytes())
            sync_tls_dropin(target,template,False,apply=True);self.assertFalse(target.exists())

    def test_encrypted_key_refuses_without_password_prompt(self):
        encrypted=self.root/'encrypted.key'
        subprocess.run(['openssl','pkey','-in',str(self.key),'-aes-256-cbc','-passout','pass:synthetic-fixture-only',
                        '-out',str(encrypted)],capture_output=True,check=True,timeout=5)
        encrypted.chmod(0o600)
        with self.assertRaises(ValueError):server_context(dict(self.config(),private_key_file=str(encrypted)))

    def test_invalid_config_and_key_permissions_fail_before_listener(self):
        self.assertIsNone(server_context(None))
        for value in ({},{'verify':False},dict(self.config(),client_url='http://localhost')):
            with self.subTest(value=value),self.assertRaises(ValueError):server_context(value)
        key=self.root/'public.key';key.write_bytes(self.key.read_bytes());key.chmod(0o644)
        with self.assertRaises(ValueError):server_context(dict(self.config(),private_key_file=str(key)))
        with self.assertRaises(OSError):server_context(dict(self.config(),private_key_file=str(self.root/'missing.key')))
