"""A server that ignores the identify tolerance has no identify rows, and every other wrong answer stays one."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import full_suite as suite
import identify_tolerance as tolerance
from error_record import unsupported_cells
from point_query_evidence import SMALL
from test_error_budget import LEDGER, REPORT

NONCE = "0" * 32
METADATA = {"servers": ["honua", "geoserver"], "runs": 1, "run_nonce": NONCE, "server_tuning": {"geoserver": {"gsr_enabled": True}},
            "tests": {tolerance.TRACK: {"point_query_env": {"GEOBENCH_POINT_FIXTURE_SHA256": SMALL}}, "geoservices-query": {}}}


def answer(*numbers):
    return 200, json.dumps({"results": [{"attributes": {"feature_name": f"feature_{number}"}} for number in numbers]}).encode()


def probe(at_feature, without, within, server="geoserver"):
    with patch.object(tolerance, "fetch", side_effect=[at_feature, without, within]):
        return tolerance.probe(server, "http://localhost:1", NONCE)


FOUND, NOTHING = answer(tolerance.FEATURE), answer()


class ToleranceTests(unittest.TestCase):
    def test_only_an_unchanged_answer_without_the_feature_shows_an_ignored_tolerance(self):
        for expected, answers in (
                (True, (FOUND, NOTHING, NOTHING)), (True, (FOUND, answer(7), answer(7))),
                (False, (FOUND, NOTHING, FOUND)), (False, (FOUND, FOUND, FOUND)), (False, (FOUND, NOTHING, answer(7))),
                (False, (NOTHING, NOTHING, NOTHING)), (False, (FOUND, (503, b""), (503, b""))),
                (False, (FOUND, (200, b"{}"), (200, b"{}"))), (False, (FOUND, (200, b'{"error": {}}'), (200, b'{"error": {}}')))):
            for server in tolerance.SERVERS:
                with self.subTest(answers=answers, server=server):
                    reason = tolerance.unsupported_reason(probe(*answers, server=server))
                    self.assertEqual(tolerance.REASON if expected else None, reason)
                    self.assertNotRegex(str(reason).lower(), "honua|geoserver")

    def test_the_probe_differs_only_in_position_and_tolerance(self):
        receipt = probe(FOUND, NOTHING, NOTHING)
        queries = [parse_qs(urlsplit(row["url"]).query) for row in receipt["answers"]]
        self.assertEqual([["5"], ["0"], ["5"]], [query.pop("tolerance") for query in queries])
        self.assertEqual(queries[1], queries[2])
        x, exact = (float(query["geometry"][0].split(",")[0]) for query in queries[1::-1])
        self.assertAlmostEqual(1.5, (x - exact) * 256, places=3)
        receipt["answers"][2]["url"] = receipt["answers"][1]["url"]
        with self.assertRaisesRegex(ValueError, "expected requests"):
            tolerance.unsupported_reason(receipt)

    def test_a_receipt_counts_only_for_its_own_pinned_run(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / tolerance.receipt_name("geoserver")
            self.assertEqual({}, tolerance.measured_unsupported(folder, METADATA))
            path.write_text(json.dumps(probe(FOUND, NOTHING, NOTHING)))
            gaps = {"geoserver": {tolerance.TRACK: tolerance.REASON}}
            self.assertEqual(gaps, tolerance.measured_unsupported(folder, METADATA))
            self.assertEqual({}, tolerance.measured_unsupported(folder, {**METADATA, "tests": {tolerance.TRACK: {}}}))
            with self.assertRaisesRegex(ValueError, "not from this run"):
                tolerance.measured_unsupported(folder, {**METADATA, "run_nonce": "1" * 32})
            contents = {path.name: path.read_bytes()}
            tolerance.require_packaged_probe(contents, METADATA, {tolerance.REPORT_KEY: gaps})
            for packaged, reported in (({}, {tolerance.REPORT_KEY: gaps}), (contents, {})):
                with self.assertRaisesRegex(ValueError, "differ from the packaged"):
                    tolerance.require_packaged_probe(packaged, METADATA, reported)

    def test_the_other_rows_remain_and_the_gap_is_never_a_win(self):
        gaps = {"geoserver": {tolerance.TRACK: tolerance.REASON}}
        metadata = {**METADATA, tolerance.REPORT_KEY: gaps}
        listed = [{"server": "geoserver", "test": tolerance.TRACK, "reason": tolerance.REASON}]
        self.assertEqual([], unsupported_cells(METADATA))
        self.assertEqual(listed, unsupported_cells(metadata))
        report = {"runs": 1, "run_metadata": metadata, "invalid_rows": [], "unsupported_cells": listed,
                  "results": {"honua": {tolerance.TRACK: {"small": {"rps": 9.0}}}, "geoserver": {}}}
        row, = LEDGER["compare_report"](Path("run/report.json"), report, "honua", None, 0.02, True)
        self.assertEqual(("competitor-unsupported", None, None), (row["status"], row["winner"], row["competitor_advantage_pct"]))
        self.assertIn(tolerance.REASON, row["notes"])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / tolerance.receipt_name("geoserver")).write_text(json.dumps(probe(FOUND, NOTHING, NOTHING)))
            missing = REPORT["missing_runs"](folder, METADATA, METADATA["servers"], 1)
        self.assertEqual({f"{server}-geoservices-query-run1.json" for server in METADATA["servers"]}
                         | {f"honua-{tolerance.TRACK}-run1.json"}, missing.keys())

    def test_the_suite_needs_the_same_gap_in_every_run(self):
        with tempfile.TemporaryDirectory() as folder:
            directories = [Path(folder) / name for name in ("one", "two")]
            for directory in directories:
                directory.mkdir()
                (directory / "benchmark-metadata.json").write_text(json.dumps(METADATA))
                (directory / tolerance.receipt_name("geoserver")).write_text(json.dumps(probe(FOUND, NOTHING, NOTHING)))
            gap, = suite.measured_support_gaps(directories)
            self.assertEqual({"job": "benchmark-geoservices-identify", "server": "geoserver", "scenarios": ["small", "medium", "large"],
                              "reason": tolerance.REASON, "receipt": "one/geoserver-identify-tolerance.json"}, gap)
            for directory in directories:
                (directory / tolerance.receipt_name("honua")).write_text(json.dumps(probe(FOUND, NOTHING, NOTHING, server="honua")))
            self.assertEqual({"honua", "geoserver"}, {gap["server"] for gap in suite.measured_support_gaps(directories)})
            (directories[1] / tolerance.receipt_name("geoserver")).write_text(json.dumps(probe(FOUND, NOTHING, FOUND)))
            with self.assertRaisesRegex(ValueError, "disagree"):
                suite.measured_support_gaps(directories)

    def test_the_probe_uses_the_address_of_the_timed_requests(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        start = script.index("get_identify_base_url() {")
        function = script[start:script.index("\n}\n", start) + 3]
        published, own = "http://127.0.0.1:39127", "http://gsr.test:8080"
        for server, settings, expected in (("honua", {}, "http://localhost:8081"), ("geoserver", {}, published),
                                           ("geoserver", {"GEOSERVER_GSR_URL": own}, own),
                                           ("geoserver", {"GEOSERVER_GSR_URL": own, "GEOBENCH_GENERATOR_HOST": "generator"}, published)):
            with self.subTest(server=server, settings=settings):
                found = subprocess.check_output(["bash", "-euc", f"{function}get_identify_base_url {server}"], text=True,
                                                env={"PATH": "/usr/bin:/bin", "GEOSERVER_URL": published, **settings})
                self.assertEqual(expected, found.strip())

    def test_the_runner_skips_the_track_and_continues(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        start = script.index('    if [ "${test}" = geoservices-identify ]; then')
        block = script[start:script.index("\n    for run in", start)]
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "benchmark-metadata.json").write_text(json.dumps(METADATA))
            (Path(folder) / tolerance.receipt_name("geoserver")).write_text(json.dumps(probe(FOUND, NOTHING, NOTHING)))
            loop = (f'set -euo pipefail\nSCRIPT_DIR="{ROOT}/scripts" RESULTS_DIR="{folder}"\nfor server in honua geoserver; do\n'
                    f'for test in geoservices-identify geoservices-query; do\n{block}\necho "RUN $server $test"\ndone\ndone')
            result = subprocess.run(["bash", "-c", loop], capture_output=True, text=True, check=True)
        self.assertEqual(["RUN honua geoservices-identify", "RUN honua geoservices-query",
                          f"Skipping geoserver/geoservices-identify: {tolerance.REASON}", "RUN geoserver geoservices-query"],
                         [line.strip() for line in result.stdout.splitlines()])


if __name__ == "__main__":
    unittest.main()
