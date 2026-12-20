import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from managed import Identity, post


class IdentityTests(unittest.TestCase):
    def test_persistent_key_and_recovery_after_lost_enrollment_response(self):
        with tempfile.TemporaryDirectory() as root:
            token = "lv_enroll_" + "1" * 64
            identity = Identity(token, Path(root))
            client = Mock()
            client.getresponse.side_effect = [
                Mock(status=401), Mock(status=200, read=lambda n: b"{}"),
                Mock(status=200, read=lambda n: b"{}")]
            self.assertEqual(post(client, identity, "agents/1/logs/batch", {}), (503, {}))
            self.assertEqual(post(client, identity, "agents/sync", {}), (200, {}))
            again = Identity(token, Path(root))
            self.assertFalse(again.pending)
            self.assertEqual(again.public, identity.public)
            post(client, again, "agents/sync", {})
            calls = client.request.call_args_list
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[0].args[1], "/api/v1/agents/enroll")
            self.assertEqual(calls[1].args[3]["Authorization"], "Bearer " + identity.identifier)
            self.assertNotEqual(calls[1].args[3]["X-Logivelle-Nonce"],
                                calls[2].args[3]["X-Logivelle-Nonce"])
            key = next(Path(root).glob("*.key"))
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            os.chmod(key, 0o644)
            with self.assertRaises(ValueError):
                Identity(token, Path(root))

    def test_hybrid_persists_both_keys_and_signs(self):
        import subprocess
        import base64
        if b"ML-DSA-65" not in subprocess.check_output(["/usr/bin/openssl", "list", "-signature-algorithms"]):
            self.skipTest("Requires OpenSSL 3.5")
        with tempfile.TemporaryDirectory() as root:
            token = "lv_hybrid_" + "2" * 64
            identity = Identity(token, Path(root))
            headers = identity.headers(token, "/api/v1/agents/sync", b"{}")
            self.assertEqual(len(base64.b64decode(headers["X-Logivelle-MLDSA65"])), 3309)
            self.assertEqual(len(headers["X-Logivelle-Signature"]), 128)
            identity.marker.touch()
            again = Identity(token, Path(root))
            self.assertEqual(again.pq, identity.pq)
            self.assertEqual(len(again.pq), 1952)
            self.assertEqual(again.pq_path.stat().st_mode & 0o777, 0o600)
            os.chmod(again.pq_path, 0o644)
            with self.assertRaises(ValueError):
                Identity(token, Path(root))
