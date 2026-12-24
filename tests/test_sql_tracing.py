import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sql_tracing


class TracedStatementsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / "trace.log"
        self.log, self.calls, self.lag = "", [], 0
        self.enterContext(patch.object(sql_tracing.time, "sleep"))

    def run_command(self, *args, **_):
        """A container whose log shows the latest line only after `lag` more reads."""
        self.calls.append(args)
        if args[:2] == ("docker", "logs"):
            self.lag -= 1
            return self.log if self.lag < 0 else self.log.rpartition("LOG:")[0]
        if mark := re.search(r"RAISE LOG '%', '([^']*)'", args[-1]):
            self.log += f"LOG:  {mark[1]}\nSTATEMENT:  {args[-1]}\n"
        return ""

    def trace(self, body=lambda: None):
        with sql_tracing.traced_statements(self.run_command, "database", self.output, {"a": 1}, {"a": 2}):
            self.log += "LOG:  first\nLOG:  last\n"
            body()

    def test_a_late_log_is_read_until_it_holds_every_entry(self):
        for lag in (0, 1, 3):
            self.log, self.lag = "", lag
            self.trace()
            self.assertEqual("LOG:  first\nLOG:  last\n", self.output.read_text())

    def test_a_log_that_stays_incomplete_fails_and_is_kept(self):
        self.lag = 10**6
        with patch.object(sql_tracing.time, "monotonic", side_effect=[0, 1, 10**6]), self.assertRaisesRegex(TimeoutError, "incomplete"):
            self.trace()
        self.assertIn("LOG:  first", self.output.read_text())
        self.assertIn("ALTER SYSTEM SET a=2", [call[-1] for call in self.calls])

    def test_a_failed_request_keeps_its_error_and_the_log(self):
        def fail():
            raise ValueError("request")
        with self.assertRaisesRegex(ValueError, "request"):
            self.trace(fail)
        self.assertEqual("LOG:  first\nLOG:  last\n", self.output.read_text())
        self.assertIn("ALTER SYSTEM SET a=2", [call[-1] for call in self.calls])
