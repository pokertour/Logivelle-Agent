import base64

import subprocess
import tempfile
import unittest
from pathlib import Path
from publish import package
from launcher import unpack


class SigningTest(unittest.TestCase):
    def test_signed_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp)/"test.pem"
            pub = Path(tmp)/"release.pub"
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt",
                            "rsa_keygen_bits:2048", "-out", key], check=True, stderr=subprocess.DEVNULL)
            subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", pub], check=True)
            signed = package(key)
            self.assertTrue(unpack(signed, pub, "0.1.0"))
            with self.assertRaises(ValueError):
                unpack(signed, pub, signed["target"])
            with self.assertRaises(ValueError):
                unpack(dict(signed, target="8.0.0"), pub, "0.1.0")
            signed["bundle"] = base64.b64encode(b"tampered").decode()
            with self.assertRaises(subprocess.CalledProcessError):
                unpack(signed, pub, "0.1.0")
