import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from managed import Reader, Spool


class ResumeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.start_db()
        self.addCleanup(lambda: self.queue.db.close())

    def start_db(self):
        self.queue = Spool(self.root/"q.db", 1000000, "test")

    def restart(self):
        self.queue.db.close()
        self.start_db()

    def reader(self, *spec):
        return Reader(self.queue, (5, "web", "prod", spec))

    def stop(self, reader):
        reader.close()
        reader.join(3)
        self.assertFalse(reader.is_alive())

    def lines(self):
        return [r[3] for r in self.queue.batch(5)]

    def wait(self, condition):
        end = time.monotonic()+6
        while not condition() and time.monotonic() < end:
            time.sleep(.04)
        self.assertTrue(condition(), self.lines())

    def initialized(self):
        with self.queue.lock:
            return self.queue.db.execute("SELECT count(*) FROM state WHERE name LIKE 'cursor:%'").fetchone()[0]

    def test_file_restart_rotation_truncation_and_partial_line(self):
        path = self.root/"web.log"
        path.write_text("before\n")
        worker = self.reader("file", str(path))
        worker.start()
        self.wait(self.initialized)
        with path.open("a") as out:
            out.write("same\nsam")
        self.wait(lambda: self.lines() == ["same"])
        self.stop(worker)
        self.restart()
        with path.open("a") as out:
            out.write("e\n")
        worker = self.reader("file", str(path))
        worker.start()
        try:
            self.wait(lambda: self.lines() == ["same", "same"])
            path.rename(self.root/"web.log.1")
            path.write_text("rotated\n")
            self.wait(lambda: len(self.lines()) == 3)
            path.write_text("truncated and grown\n")
            self.wait(lambda: len(self.lines()) == 4)
            self.assertEqual(self.lines(), ["same", "same", "rotated", "truncated and grown"])
        finally:
            self.stop(worker)

    def test_rollback_cursor_and_line_together(self):
        self.queue.db.execute("CREATE TRIGGER fail BEFORE INSERT ON queue BEGIN SELECT RAISE(ABORT,'fail'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.queue.put(5,"web","prod",b"row",("cursor:5",1))
        self.assertIsNone(self.queue.get("cursor:5",None))
        self.assertEqual(self.lines(), [])

    def test_journal_resume(self):
        def event(cursor):
            return json.dumps(dict(__CURSOR=cursor, __REALTIME_TIMESTAMP="123000000",
                                   _HOSTNAME="host", MESSAGE="same", _PID="3")).encode()
        with patch.object(Reader, "follow_command",return_value=[event("abc")]):
            self.reader("journald","web.service").run()
        self.restart()
        with patch.object(Reader, "follow_command",return_value=[event("abc"),event("def")]) as cmd:
            self.reader("journald","web.service").run()
            self.assertIn("--after-cursor=abc",cmd.call_args.args[0])
        self.assertEqual(len(self.lines()),2)
        self.assertTrue(self.lines()[0].endswith("host web.service[3]: same"))

    def test_docker_boundary_with_repeated_identical_records(self):
        stamp = "2099-12-01T10:00:00.123456789Z"
        line = (stamp+" same\n").encode()
        with patch.object(Reader,"follow_command",return_value=[line,line]):
            self.reader("docker","abc","both",0).run()
        self.restart()
        with patch.object(Reader,"follow_command",return_value=[line,line,line]) as cmd:
            self.reader("docker","abc","both",0).run()
            self.assertIn(stamp,cmd.call_args.args[0])
        self.assertEqual(self.lines(),["same"]*3)

    @unittest.skipUnless(os.getenv("LV_TEST_DOCKER"), "Requires Docker")
    def test_docker_restart_and_replacement(self):
        def container(message):
            ident = subprocess.check_output(["docker","run","-d","--rm","alpine:3.22",
                "sh","-c",f"echo {message}; sleep 2; echo second; sleep 20"],text=True).strip()
            self.addCleanup(subprocess.run,["docker","stop","-t","0",ident],stdout=subprocess.DEVNULL)
            return ident
        first = container("first")
        worker = self.reader("docker",first,"both",300)
        worker.start()
        self.wait(lambda:self.lines()==["first"])
        self.stop(worker)
        self.restart()
        time.sleep(2.2)
        worker = self.reader("docker",first,"both",300)
        worker.start()
        self.wait(lambda:self.lines()==["first","second"])
        self.stop(worker)
        worker = self.reader("docker",container("replacement"),"both",0)
        worker.start()
        self.wait(lambda:self.lines()==["first","second","replacement"])
        self.stop(worker)

    @unittest.skipUnless(os.getenv("LV_TEST_JOURNAL"), "Requires systemd")
    def test_real_journal(self):
        unit = f"logivelle-resume-{os.getpid()}.service"
        worker = self.reader("journald", unit)
        worker.start()
        self.wait(self.initialized)
        subprocess.run(["systemd-run", "--unit="+unit, "--description=Checkpoint test", "--collect", "/bin/sh", "-c",
                        "echo first-marker; sleep 2; echo second-marker; sleep 1"], check=True)
        self.wait(lambda:any(line.endswith(": first-marker") for line in self.lines()))
        self.stop(worker)
        self.restart()
        time.sleep(2.2)
        worker = self.reader("journald", unit)
        worker.start()
        self.wait(lambda:any(line.endswith(": second-marker") for line in self.lines()))
        self.stop(worker)
        self.assertEqual(sum(line.endswith(": first-marker") for line in self.lines()), 1)

class GateTest(unittest.TestCase):
    @patch("managed.secrets.randbelow", return_value=0)
    @patch("managed.time.monotonic", return_value=10)
    def test_bounded_delay_and_recovery(self, clock, random):
        from managed import DeliveryGate
        gate = DeliveryGate()
        self.assertTrue(gate.ready())
        self.assertEqual([gate.failed() for _ in range(7)], [1, 2, 4, 8, 16, 30, 30])
        self.assertFalse(gate.ready())
        clock.return_value = 40
        self.assertTrue(gate.ready())
        gate.connected()
        self.assertEqual(gate.failed(), 1)
