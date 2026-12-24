"""A resumed campaign keeps wrong answers and lists every run it measured again."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
from k6_results import record_exit_status
from superseded_runs import KEPT, REPLACED, read_record, report_lines
from test_error_budget import summary


class SupersededRunTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.result = self.folder / "geoserver-wms-filtered-run2.json"

    def leave(self, contents, status):
        self.result.with_suffix(".log").write_text("log")
        if contents is not None:
            self.result.write_text(contents if isinstance(contents, str) else json.dumps(contents))
        record_exit_status(self.result, status)

    def resume(self):
        return subprocess.run([sys.executable, str(ROOT / "scripts/superseded_runs.py"), "--results-dir", str(self.folder),
                               "--server", "geoserver", "--test", "wms-filtered", "--run", "2"],
                              capture_output=True, text=True, check=False).returncode

    def test_a_possible_wrong_answer_is_never_measured_again(self):
        unclassified = summary()
        unclassified["metrics"]["errors"]["passes"] += 1
        for contents, status in ((summary(wrong=1), 99), (summary(wrong=1), 0), (summary(wrong=1), 137), (summary(), 99),
                                 (None, 99), (None, 137), ("", 137), ('{"metrics":', 137), ({}, 137), (unclassified, 105)):
            with self.subTest(status=status, contents=str(contents)[:20]):
                self.leave(contents, status)
                before = {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()}
                self.assertEqual(KEPT, self.resume())
                self.assertEqual(before, {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()})
                self.result.unlink(missing_ok=True)

    def test_a_run_that_was_cut_short_is_archived_and_listed(self):
        self.assertEqual((REPLACED, []), (self.resume(), read_record(self.folder)))
        for number, status in enumerate((137, 105), 1):
            self.leave(summary(), status)
            self.assertEqual(REPLACED, self.resume())
            entry = read_record(self.folder)[-1]
            self.assertEqual({"server": "geoserver", "test": "wms-filtered", "run": "run2", "reasons": [f"k6 exited with status {status}"],
                              "files": f"superseded/{number}"}, entry)
            archived = {str(path.relative_to(self.folder / entry["files"])) for path in (self.folder / entry["files"]).rglob("*.*")}
            self.assertLessEqual({"geoserver-wms-filtered-run2.log", "k6-status/geoserver-wms-filtered-run2.json"}, archived)
            self.assertIn(self.result.name, archived)
            self.assertFalse(self.result.exists())
        lines = "\n".join(report_lines(read_record(self.folder)))
        self.assertIn("`geoserver/wms-filtered/run2`: k6 exited with status 105", lines)


class RunnerRefusalTests(unittest.TestCase):
    def block(self, start, end, setup):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        body = script[script.index(start):]
        body = body[:body.index(end)]
        return subprocess.run(["bash", "-c", f"{setup}\n{body}"], env={"PATH": os.environ["PATH"]},
                              capture_output=True, text=True, check=False)

    def test_only_a_run_of_one_server_can_resume(self):
        for measured, other in (("honua", "geoserver"), ("geoserver", "honua"), ("qgis", "honua")):
            with self.subTest(measured=measured), tempfile.TemporaryDirectory() as folder:
                def start(resume, *servers, folder=folder):
                    return self.block('for result in "${RESULTS_DIR}"', "\nSTACK_ACTIVE=0",
                                      f'RESULTS_DIR="{folder}" RESUME_EXISTING={resume} SERVERS=({" ".join(servers)})').returncode

                (Path(folder) / f"{measured}-runtime.json").write_text("{}")
                (Path(folder) / "superseded-runs.json").write_text("[]")
                self.assertEqual([0, 0], [start(0, measured, other), start(1, measured, other)])
                (Path(folder) / f"{measured}-wmts-run1.json").write_text("{}")
                self.assertEqual([2, 0], [start(0, measured), start(1, measured)])
                self.assertEqual([2, 2, 2], [start(1, measured, other), start(1, other, measured), start(1, other)])


if __name__ == "__main__":
    unittest.main()
