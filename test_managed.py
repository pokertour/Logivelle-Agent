import tempfile
import unittest
from unittest.mock import patch
from managed import Spool, capacity, deliver, inputs


class ManagedTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = directory.name+"/queue.db"
        self.queue = Spool(self.path, 1000, "test")

    def tearDown(self):
        self.queue.db.close()

    @patch("managed.post")
    def test_outage_restart_ack(self, post):
        self.queue.put(3, "web", "stage", b"sample")
        post.return_value = (503, {})
        with self.assertRaises(RuntimeError):
            deliver(None, "", self.queue, 3)
        self.queue.db.close()
        self.queue = Spool(self.path, 1000, "test")
        self.assertEqual(self.queue.count(), 1)
        post.return_value = (201, {"accepted": 1})
        deliver(None, "", self.queue, 3)
        self.assertEqual(post.call_args.args[3]["logs"], ["sample"])
        self.assertEqual(self.queue.count(), 0)

    def test_bound_and_route_removal(self):
        self.assertEqual(capacity("1MB"), 1048576)
        self.queue.put(1, "api", "", b"x"*1000)
        self.queue.put(1, "api", "", b"a")
        self.queue.put(2, "api", "", b"b")
        self.queue.retire({2})
        self.assertEqual(self.queue.get("dropped", 0), 2)
        self.assertEqual(self.queue.batch(2)[0][3], "b")

    @patch("managed.discovered")
    def test_labels(self, discovered):
        discovered.return_value = [("cid", "nginx", {"logivelle.application": "Shop",
            "logivelle.stream": "web", "logivelle.environment": "staging"})]
        self.assertEqual(list(inputs({"sources":[{"type":"docker","discovery":True}]})),
                         [("Shop/web","nginx","staging",("docker","cid"))])

class PermissionsTest(unittest.TestCase):
    @patch("managed.subprocess.run")
    def test_journal_restricted_view(self, run):
        from managed import probe
        run.return_value.returncode = 0
        run.return_value.stderr = b"Hint: You are currently not seeing messages from other users and the system."
        self.assertEqual(probe(("journald", "ssh.service")), "denied")
        run.return_value.stderr = b""
        self.assertIsNone(probe(("journald", "ssh.service")))
