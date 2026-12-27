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
    def test_log_patterns_and_local_boundary(self):
        from pathlib import Path
        from managed import central_sources, RuntimeSettings, DEFAULTS
        root = Path(self.path).parent
        (root/"app.log").touch()
        (root/"app.log.gz").touch()
        (root/"copy.log").symlink_to(root/"app.log")
        (root/"link").symlink_to(root)
        settings = RuntimeSettings(central_sources(dict(mode="central", file_roots=[str(root)])), self.queue)
        def apply(*paths):
            return settings.apply(dict(revision=1, values=dict(DEFAULTS, inventories=["file"], paths=list(paths))))
        self.assertFalse(apply("/etc/test.log"))
        self.assertFalse(apply(str(root/"../test.log")))
        self.assertFalse(apply(str(root/".env")))
        self.assertTrue(apply(str(root/"*.log"), str(root/"app.log"), str(root/"link/*.log"), str(root/"missing/*.log")))
        self.assertEqual(len(settings.discover()[0]), 1)
        self.assertEqual([x["status"] for x in settings.discovery["checks"]], ["ok","ok","denied","missing"])
        restored = RuntimeSettings(central_sources(dict(mode="central", file_roots=[])), self.queue)
        self.assertEqual(restored.discover()[0], [])

    def test_docker_failure_report(self):
        from managed import central_sources, RuntimeSettings, DEFAULTS
        with patch("managed.shutil.which", return_value="/usr/bin/docker"), patch.dict("os.environ", DOCKER_HOST="unix:///test"):
            settings = RuntimeSettings(central_sources(dict(mode="central")), self.queue)
            self.assertTrue(settings.apply(dict(revision=1, values=dict(DEFAULTS, inventories=["docker"]))))
            with patch("managed.subprocess.check_output", side_effect=PermissionError):
                self.assertEqual(settings.discover()[0], [])
            self.assertEqual(settings.discovery["docker"], "failed")


    def test_central_requires_server_activation(self):
        from managed import central_sources, RuntimeSettings, DEFAULTS
        config = central_sources({"mode":"central", "file_roots":[], "sources":[{"type":"file"}]})
        settings = RuntimeSettings(config, self.queue)
        self.assertIn("syslog", settings.report()["standby"])
        self.assertEqual(settings.discover()[0], [])
        self.assertTrue(settings.apply(dict(revision=7, values=dict(DEFAULTS, inventories=["syslog"]))))
        self.assertEqual(settings.discover()[0][0][3], ("syslog","127.0.0.1",5514))
        self.assertFalse(settings.apply(dict(revision=8, values=dict(DEFAULTS, inventories=["file"]))))
        self.assertEqual(settings.report()["revision"], 7)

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

    def test_outage_and_diagnostic_receipts(self):
        self.queue.transition("source","denied",4,"file")
        self.queue.transition("connection","offline")
        self.queue.put(4,"web","prod",b"private message")
        self.queue.put(4,"web","prod",b"x"*1001)
        self.queue.db.close()
        self.queue = Spool(self.path,1000,"test")
        self.queue.transition("source","denied",4,"file")
        first = self.queue.snapshot()
        self.assertEqual(first["lost"],1)
        self.assertTrue(first["oldest"])
        self.assertNotIn("private message",str(first))
        self.assertEqual([e["code"] for e in first["events"]],["denied","offline"])
        self.queue.acknowledge(first,"wrong-ack")
        self.assertEqual(first["events"],self.queue.snapshot()["events"])
        self.queue.transition("connection","online")
        self.queue.transition("source","running",4,"file")
        self.queue.remove(self.queue.batch(4))
        self.queue.acknowledge(first,first["events"][-1]["uid"])
        second = self.queue.snapshot()
        self.assertEqual(second["lost"],0)
        self.assertEqual([e["code"] for e in second["events"]],["online","running","drained"])
        self.assertEqual(second["events"][-1]["count"],1)

    @patch("managed.signal.signal")
    @patch("managed.os.umask")
    def test_existing_cursor_never_overwrites_credential(self, *_):
        import json
        from pathlib import Path
        import managed
        root = Path(self.path).parent
        token = "lv_agent_"+"a"*64
        (root/"token").write_text(token)
        (root/"config").write_text(json.dumps({"server":{"url":"test","token_file":str(root/"token")},
                                               "buffer":{"directory":str(root)}}))
        q = Spool(root/"queue.sqlite",10000,"test")
        q.set("cursor:5:file:example",{"offset":100})
        q.set("routes",{"app":5})
        q.put(5,"web","prod",b"offline")
        q.db.close()
        with patch("managed.post",side_effect=[(503,{}),(201,{"accepted":1})]) as send, \
             patch("managed.threading.Event.wait",side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                managed.run(root/"config",lambda url:None)
        self.assertEqual([call.args[1] for call in send.call_args_list],[token,token])

    def test_estimate_and_bound(self):
        with patch("managed.time.time",return_value=100):
            self.assertIsNone(self.queue.snapshot()["eta"])
        self.queue.put(5,"a","",b"a"*435)
        with patch("managed.time.time",return_value=110):
            self.assertEqual(self.queue.snapshot()["eta"],10)
        for i in range(510):
            self.queue.transition("source","missing",i,"file")
        self.assertEqual(len(self.queue.snapshot()["events"]),40)
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM diagnostics").fetchone()[0],500)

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

class InventoryTest(unittest.TestCase):
    @patch("managed.subprocess.check_output")
    def test_inventory_and_consent(self, read):
        from managed import desired_inputs
        config = {"sources":[{"type":"docker","inventory":True}]}
        catalog = []
        def discover(ident):
            read.return_value = (ident*64+"\tshop-api\tphp:8\trunning\tshop\tapi\t1\tFalse\n").encode()
            return list(inputs(config,catalog))
        first = discover("a")
        self.assertEqual(desired_inputs(first,{},[]),set())
        second = discover("b")
        self.assertEqual(first[0][0], second[0][0])
        self.assertEqual(catalog[0]["image"],"php:8")
        self.assertEqual(desired_inputs(second,{"compose:shop/api/1":7},[{"id":7,"channel":"stderr","history":300}]),
                         {(7,"shop-api","",("docker","b"*64,"stderr",300))})

    @patch.dict("os.environ",{"LV_DOCKER_INVENTORY":"1"})
    @patch("managed.subprocess.check_output")
    def test_stopped_container_is_visible_without_starting_reader(self, read):
        read.return_value = ("a"*64+"\tdb\tpostgres:17\texited\t\t\t\t\n").encode()
        catalog=[]
        self.assertEqual(list(inputs({"sources":[]},catalog)),[])
        self.assertEqual(catalog[0]["source"], "docker:db")

    def test_inventory_ignores_file_symlinks(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            first=Path(d)/"web.log"
            first.touch()
            (Path(d)/"link.log").symlink_to(first)
            catalog=[]
            list(inputs({"sources":[{"type":"file","inventory":True,"path":d+"/*.log"}]},catalog))
            self.assertEqual([x["name"] for x in catalog],[str(first)])

class SettingsTest(unittest.TestCase):
    def test_apply_restart_reject_reset_and_standby(self):
        from managed import RuntimeSettings, DEFAULTS
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            Path(d, "web.log").touch()
            config = {"sources":[{"type":"file","inventory":"standby","path":d+"/*.log"}]}
            queue = Spool(d+"/state.db", 1000, "one")
            settings = RuntimeSettings(config,queue)
            self.assertEqual(settings.discover()[0],[])
            queue.put(1,"web","",b"a"*600)
            values = dict(DEFAULTS,buffer_percent=40,interval=20,batch=10,inventories=["file"])
            self.assertTrue(settings.apply(dict(revision=1,values=values)))
            self.assertEqual(queue.limit,400)
            self.assertEqual(queue.count(),1)
            self.assertEqual(len(settings.discover()[0]),1)
            queue.db.close()
            queue = Spool(d+"/state.db",1000,"one")
            settings = RuntimeSettings(config,queue)
            self.assertEqual(settings.report()["revision"],1)
            for invalid in [dict(batch=0),dict(interval=True),dict(buffer_percent=200),
                            dict(path="/etc"),dict(inventories=["docker"])]:
                self.assertFalse(settings.apply(dict(revision=2,values=dict(values,**invalid))))
                self.assertEqual(settings.report()["rejected"],2)
                self.assertEqual(settings.current["values"],values)
            settings.apply(dict(revision=3,values=dict(values,disabled=["file"])))
            self.assertEqual(settings.discover()[0],[])
            restored = RuntimeSettings({},queue)
            self.assertEqual(restored.current["values"]["disabled"], ["file"])
            self.assertEqual(restored.current["values"]["inventories"], [])
            settings.apply(dict(revision=4,values=DEFAULTS))
            self.assertEqual(queue.limit,1000)
            queue.db.close()

class ResilienceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = directory.name+"/queue.db"
        self.q = Spool(self.path, 100000, "test")
        self.addCleanup(lambda: self.q.db.close())

    @patch("managed.post")
    def test_lost_ack_restart_and_changed_batch_limit(self, post):
        for _ in range(2):
            self.q.put(1, "api", "", b"same")
        post.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            deliver(None, "", self.q, 1)
        original = post.call_args.args[3]
        self.q.db.close()
        self.q = Spool(self.path, 100000, "test")
        self.q.put(1, "api", "", b"same")
        post.side_effect = None
        post.return_value = (429, {})
        with self.assertRaises(RuntimeError):
            deliver(None, "", self.q, 1, 1)
        post.return_value = (201, {"accepted": 1, "excluded": 1})
        deliver(None, "", self.q, 1, 1)
        self.assertEqual(post.call_args.args[3], original)
        self.assertEqual(self.q.count(), 1)
        post.return_value = (201, {"accepted": 1})
        deliver(None, "", self.q, 1)
        self.assertNotEqual(post.call_args.args[3]["delivery_id"], original["delivery_id"])
        self.assertEqual(self.q.used, 0)

    def test_full_buffer_defers_checkpoint(self):
        self.q.limit = 120
        self.q.put(1, "api", "", b"a", ("cursor", 1))
        with self.assertRaises(BufferError):
            self.q.put(1, "api", "", b"b", ("cursor", 2))
        self.assertEqual(self.q.get("cursor", None), 1)
        self.q.remove(self.q.batch(1))
        self.q.put(1, "api", "", b"b", ("cursor", 2))
        self.assertEqual(self.q.get("cursor", None), 2)
        self.assertEqual(self.q.get("dropped", 0), 0)

    def test_disk_full_rolls_back_cursor_and_queue(self):
        import sqlite3
        pages = self.q.db.execute("PRAGMA page_count").fetchone()[0]
        self.q.db.execute(f"PRAGMA max_page_count={pages}")
        with self.assertRaises(sqlite3.OperationalError) as failure:
            self.q.put(1, "api", "", b"x"*64000, ("cursor", 1))
        self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        self.assertEqual(self.q.used, 0)
        self.assertIsNone(self.q.get("cursor", None))
        self.q.db.execute("PRAGMA max_page_count=10000")
        self.q.put(1, "api", "", b"x"*64000, ("cursor", 1))
        self.assertEqual(self.q.count(), 1)

class PreviewTest(unittest.TestCase):
    def test_only_local_metadata_is_returned(self):
        from managed import preview
        from pathlib import Path
        import json
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "app.log"
            path.write_text('skip\n[2026-01-01] prod.ERROR: secret\n{"message":"secret"}\nINFO:test:secret\n')
            spec = ("file", str(path))
            inputs = [(name, "", "", spec) for name in ("local", "file:test")]
            request = dict(id="a"*32, source="file:test")
            catalog = [dict(source="file:test")]
            response = preview(request, inputs, catalog, [dict(source="local")])
            self.assertTrue(response["duplicate"])
            self.assertEqual([x["format"] for x in response["lines"]], ["laravel","json","python"])
            self.assertNotIn("secret", json.dumps(response))
            self.assertEqual(preview(request, inputs, [], [])["status"], "missing")
            path.unlink()
            path.symlink_to("/dev/null")
            self.assertNotEqual(preview(request, inputs, catalog, [])["status"], "ok")
