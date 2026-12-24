"""A standard run with an over-budget server is accounted for, not dropped."""

import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import full_suite as suite
import full_suite_report
from benchmark_findings import BenchmarkFindings, series_verdicts
from error_budget import error_counts
from point_map_evidence import MissingSamples

CALIBRATION = runpy.run_path(str(ROOT / "scripts/compare-benchmark-calibration.py"))
TRACK = "wms-filtered"
CELL = f"benchmark-{TRACK}/range"


def findings(failed_server=None):
    """Record one run in which each server has 1,000 requests and at most one server is over the budget."""
    results, failed = {}, []
    for server in suite.SERVERS:
        counts = error_counts(50 if server == failed_server else 0, 1000)
        if server == failed_server:
            failed.append({"server": server, "test": TRACK, "scenario": "range", "status": "failed",
                           "reasons": ["run1: over"], "explicit_errors": counts})
        else:
            results[server] = {TRACK: {"range": {"explicit_errors": counts}}}
    found = BenchmarkFindings()
    found.add_report(results, failed)
    return found


def track_run(measured=0, warmup=0):
    """Return a run with explicit errors in the timed range scenario and in the warmup."""
    metrics = {}
    for suffix, errors, requests in (("", measured + warmup, 10_000), ("{query_type:range}", measured, 4000), ("{query_type:like}", 0, 4000)):
        metrics["explicit_errors" + suffix] = {"passes": errors, "fails": requests - errors}
        metrics["requests_started" + suffix] = {"count": requests}
    return suite.TrackRun(Path("run"), "geoserver", TRACK, {"id": f"benchmark-{TRACK}", "scenarios": {"range": 10, "like": 10}},
                          {}, {"metrics": metrics})


class BenchmarkFindingsTests(unittest.TestCase):
    def test_one_failed_pair_fails_the_cell_and_names_its_server(self):
        verdicts = series_verdicts([findings(), findings("geoserver"), findings()])
        self.assertEqual({CELL: {"verdict": "invalid", "responsible": ["geoserver"], "reasons": ["pair 2: geoserver run1: over"],
                                 "explicit_errors": {"geoserver": error_counts(50, 3000), "honua": error_counts(0, 3000)}}}, verdicts)
        self.assertEqual({}, series_verdicts([findings(), findings()]))

    def test_both_servers_can_be_responsible(self):
        verdict = series_verdicts([findings("honua"), findings("geoserver")])[CELL]
        self.assertEqual(["geoserver", "honua"], verdict["responsible"])

    def test_the_series_withholds_the_failed_cell_and_keeps_the_run(self):
        job = f"benchmark-{TRACK}"
        jobs = {job: {"orders": [suite.SERVERS, suite.SERVERS[::-1]]}}

        def replay(number, _jobs, *, findings):
            findings.add_report(*fixtures[number])
            return jobs[job]["orders"][number], {job: [f"{number}a", f"{number}b"]}

        clean = {server: {TRACK: {"range": {"explicit_errors": error_counts(0, 1000)}}} for server in suite.SERVERS}
        failed = {"server": "honua", "test": TRACK, "scenario": "range", "reasons": ["run1: over"], "explicit_errors": error_counts(9, 1000)}
        fixtures = [(clean, []), ({"geoserver": clean["geoserver"]}, [failed])]
        with patch.object(suite, "benchmark", side_effect=replay):
            measured, withheld, verdicts = suite.benchmark_series(range(2), jobs)
        self.assertEqual({job}, measured)
        self.assertEqual({CELL: ["pair 2: honua run1: over"]}, withheld)
        self.assertEqual(["honua"], verdicts[CELL]["responsible"])

    def record(self, run, problem):
        found = BenchmarkFindings()
        with patch.object(suite.point_map_evidence, "standard", side_effect=problem):
            suite.record_samples(run, None, found)
        return found

    def test_an_error_in_place_of_a_sample_fails_only_its_scenario(self):
        found = self.record(track_run(measured=3), MissingSamples("run.log", {"range": 2}, samples={"like": {}}))
        reason, = found.failed_servers(CELL)["geoserver"]
        self.assertIn("replaced 2 timed and 0 warmup samples (the run had 3 of 10,000 (0.03%))", reason)
        self.assertEqual({}, found.failed_servers(f"benchmark-{TRACK}/like"))
        self.assertEqual({"like": {}}, found.map_samples[f"benchmark-{TRACK}"]["geoserver"])

    def test_errors_explain_no_more_samples_than_they_replaced(self):
        for run, missing in ((track_run(), {"range": 1}), (track_run(measured=3), {"range": 4}),
                             (track_run(measured=3), {"like": 1}), (track_run(warmup=3), {"range": 1})):
            with self.subTest(missing=missing), self.assertRaises(MissingSamples):
                self.record(run, MissingSamples("run.log", missing))
        with self.assertRaises(MissingSamples):
            self.record(track_run(measured=3), MissingSamples("run.log", {}, warmup={"range": 1}))
        self.assertTrue(self.record(track_run(warmup=1), MissingSamples("run.log", {}, warmup={"range": 1})).failures)

    def test_an_error_never_explains_a_wrong_sample_or_a_harness_fault(self):
        for problem in ("wrong pixels", "generator flags differ from plan", "declared warm_tile_cache", "malformed tile sample"):
            with self.subTest(problem=problem), self.assertRaisesRegex(ValueError, problem):
                self.record(track_run(measured=3, warmup=3), ValueError(problem))

    def test_a_failed_calibration_trial_is_recorded_with_its_server(self):
        steady = {"rps": 10, "p95": 5}
        samples = {(TRACK, "range", server): {"four": [steady] * 3, "eight": [steady] * 3} for server in suite.SERVERS}
        result = CALIBRATION["compare_rows"](samples, {(TRACK, "range", "geoserver"): ["on 8 CPUs, trial 2: run1: over"]})
        self.assertFalse(result["eligible"])
        failed, = suite.classify_calibration(result, set(samples), lambda row: (row["track"], row["scenario"], row["server"]))
        self.assertEqual(["geoserver on 8 CPUs, trial 2: run1: over"], failed["details"])
        self.assertIn("geoserver on 8 CPUs", full_suite_report.reason(
            CELL, {"invalid_calibrations": [{"job": "benchmark-wms-getmap", **failed, "track": suite_family(TRACK)}]}))

    def test_the_review_keeps_the_other_measurement_and_lists_a_failed_workload(self):
        verdict = series_verdicts([findings("honua")])[CELL]
        workload = "benchmark-concurrent/workload:10:bbox"
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "run").mkdir()
            (Path(temp) / "run/benchmark-metadata.json").write_text(json.dumps({"tests": {TRACK: {}, "concurrent": {}}}))
            with patch.object(suite, "benchmark_metrics", return_value={"rps": 50, "p95": 7}):
                rows = full_suite_report.over_budget_benchmarks({CELL: verdict, workload: verdict}, {"benchmark": ["run"]}, Path(temp))
        self.assertEqual({"geoserver": {"rps": 50, "p95": 7}}, rows[CELL]["measured"])
        self.assertEqual({}, rows[workload]["measured"])
        text = full_suite_report.markdown({"planned": 1, "compared": 0, "cells": {}, "over_budget_workloads": {workload: verdict}})
        self.assertIn(f"- `{workload}`: pair 1: honua run1: over", text)


def suite_family(track):
    """Return the calibration probe whose family covers a track."""
    return next(probe for probe, family in suite.PLAN["benchmark"]["calibration_families"].items() if track in family)


if __name__ == "__main__":
    unittest.main()
