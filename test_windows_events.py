import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import windows_events


class WindowsTests(unittest.TestCase):
    @patch.dict(os.environ, {"SystemRoot": "C:/Windows"})
    @patch("subprocess.check_output")
    def test_records(self, execute):
        execute.return_value = """<Events><Event xmlns="urn:event"><System><EventRecordID>5</EventRecordID>
            <Level>2</Level><Provider Name="Sample"/><EventID>42</EventID>
            <TimeCreated SystemTime="2026-02-01"/></System></Event></Events>""".encode("utf-16")
        record, line = windows_events.query("System", 4)[0]
        self.assertEqual(record, 5)
        self.assertIn('"level": "error"', line)
        self.assertIn("/q:*[System[EventRecordID > 4]]", execute.call_args.args[0])

    @patch("windows_events.query", side_effect=[[(5, "")], [(6, "ok"), (7, "retry")]])
    def test_checkpoint_only_on_ack(self, query):
        def send(line):
            if line == "retry":
                raise RuntimeError()
        with tempfile.TemporaryDirectory() as state:
            with self.assertRaises(RuntimeError):
                windows_events.follow("System", state, send)
            self.assertEqual((Path(state)/"System.cursor").read_text(), "6")
