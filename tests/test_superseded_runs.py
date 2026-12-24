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
                                 (None, 99), ('{"metrics":', 137), ({}, 137), (unclassified, 105)):
            with self.subTest(status=status, contents=str(contents)[:20]):
                self.leave(contents, status)
                before = {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()}
                self.assertEqual(KEPT, self.resume())
                self.assertEqual(before, {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()})
                self.result.unlink(missing_ok=True)

    def test_a_run_that_was_cut_short_is_archived_and_listed(self):
        self.assertEqual((REPLACED, []), (self.resume(), read_record(self.folder)))
        for number, (contents, reason) in enumerate(((summary(), "k6 exited with status 137"), (None, "k6 left no summary")), 1):
            self.leave(contents, 137)
            self.assertEqual(REPLACED, self.resume())
            entry = read_record(self.folder)[-1]
            self.assertEqual({"server": "geoserver", "test": "wms-filtered", "run": "run2", "reasons": [reason],
                              "files": f"superseded/{number}"}, entry)
            archived = {str(path.relative_to(self.folder / entry["files"])) for path in (self.folder / entry["files"]).rglob("*.*")}
            self.assertLessEqual({"geoserver-wms-filtered-run2.log", "k6-status/geoserver-wms-filtered-run2.json"}, archived)
            self.assertEqual(contents is not None, self.result.name in archived)
            self.assertFalse(self.result.exists())
        lines = "\n".join(report_lines(read_record(self.folder)))
        self.assertIn("`geoserver/wms-filtered/run2`: k6 left no summary", lines)


class RunnerRefusalTests(unittest.TestCase):
    def block(self, start, end, setup):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        body = script[script.index(start):]
        body = body[:body.index(end)]
        return subprocess.run(["bash", "-c", f"{setup}\n{body}"], env={"PATH": os.environ["PATH"]},
                              capture_output=True, text=True, check=False)

    def test_measurements_are_overwritten_by_no_run(self):
        with tempfile.TemporaryDirectory() as folder:
            def start(resume):
                return self.block('if [[ "${RESUME_EXISTING}" != 1 ]]', "\nSTACK_ACTIVE=0",
                                  f'RESULTS_DIR="{folder}" RESUME_EXISTING={resume}').returncode

            self.assertEqual(0, start(0))
            (Path(folder) / "honua-wmts-run1.json").write_text("{}")
            self.assertEqual((2, 0), (start(0), start(1)))

    def test_the_lookup_oracle_requires_the_search_radius_of_both_servers(self):
        options = [f"-Dorg.geoserver.wms.featureinfo.{name}" for name in ("render.enabled=false", "minBuffer=3")]

        def start(java, servers="honua geoserver", pin="x"):
            return self.block('if [[ -n "${GEOBENCH_POINT_FIXTURE_SHA256:-}" && ', "\ncase", (
                f"TESTS=(wms-getfeatureinfo) SERVERS=({servers}) GEOBENCH_POINT_FIXTURE_SHA256={pin}\n"
                f'GEOSERVER_EXTRA_JAVA_OPTS="{java}"')).returncode

        self.assertEqual(0, start(" ".join(options)))
        self.assertEqual([2, 2, 2], [start(""), start(options[0]), start(options[1])])
        self.assertEqual([0, 0], [start("", servers="honua"), start("", pin="")])


if __name__ == "__main__":
    unittest.main()
