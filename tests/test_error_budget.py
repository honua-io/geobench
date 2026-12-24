"""One explicit-error budget for standard tracks, the loss ledger and publication."""

import contextlib
import copy
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE, budget_failure, error_counts
from k6_results import budget_failures, integrity_failures, validation_failures

REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
PUBLISHER = runpy.run_path(str(ROOT / "scripts/publish-results.py"))
SCENARIOS = ("equality", "range", "like")
TRACK = "attribute-filter"


def rate(true, total):
    return {"passes": true, "fails": total - true, "value": true / total}


def summary(errors=None, *, warmup_errors=0, wrong=0, requests=10_000):
    """Build a k6 summary. errors maps a scenario to its explicit errors."""
    errors = errors or {}
    trend = {"med": 1.0, "p(95)": 2.0, "p(99)": 3.0, "min": 0.5, "max": 4.0}
    metrics = {}
    for name in SCENARIOS:
        tag, explicit, bad = f"{{query_type:{name}}}", errors.get(name, 0), wrong if name == "range" else 0
        metrics.update({
            "http_reqs" + tag: {"count": requests, "rate": 1}, "http_req_duration" + tag: {**trend, "p(95)": 900.0},
            "successful_duration" + tag: trend, "http_req_failed" + tag: rate(explicit, requests),
            "errors" + tag: rate(explicit + bad, requests), "explicit_errors" + tag: rate(explicit, requests),
            "wrong_answers" + tag: rate(bad, requests)})
    total, explicit = requests * len(SCENARIOS) + 100, sum(errors.values()) + warmup_errors
    metrics.update({
        "http_reqs": {"count": total, "rate": 1}, "http_req_duration": trend, "http_req_failed": rate(explicit, total),
        "errors": rate(explicit + wrong, total), "explicit_errors": rate(explicit, total),
        "wrong_answers": rate(wrong, total),
        "checks": {"passes": total - explicit - wrong, "fails": explicit + wrong, "value": 1 - (explicit + wrong) / total}})
    return {"metrics": metrics}


class BudgetTests(unittest.TestCase):
    def test_boundary(self):
        self.assertIsNone(budget_failure(error_counts(999, 1_000_000)))
        for requests in (1000, 3000, 7000, 9000, 1_000_000):
            self.assertIsNone(budget_failure(error_counts(requests // 1000, requests)))
        self.assertEqual("explicit error rate 0.1001% exceeds 0.1%", budget_failure(error_counts(1001, 1_000_000)))
        self.assertEqual("explicit error rate 27.3% exceeds 0.1%", budget_failure(error_counts(273, 1000)))

    def test_budget_applies_to_measured_explicit_errors_only(self):
        self.assertEqual([], validation_failures(summary({"range": 10}, warmup_errors=90)))
        self.assertEqual([], budget_failures(summary({"range": 10}, warmup_errors=90)))
        over = summary({"range": 11})
        self.assertEqual([], validation_failures(over))
        self.assertEqual(["explicit error rate 0.11% exceeds 0.1%: {'query_type': 'range'}"], budget_failures(over))

    def test_one_wrong_answer_is_fatal_in_any_phase(self):
        self.assertIn("wrong answers: 1 of 30100", validation_failures(summary(wrong=1)))
        warmup = summary()
        for name, value in (("errors", 1), ("wrong_answers", 1)):
            warmup["metrics"][name] = rate(value, 30_100)
        warmup["metrics"]["checks"] = rate(30_099, 30_100)
        self.assertIn("wrong answers: 1 of 30100", validation_failures(warmup))

    def test_unclassified_or_missing_outcomes_fail(self):
        for mutate in (
            lambda m: m.update(errors=rate(5, 30_100)),
            lambda m: m.pop("wrong_answers"),
            lambda m: m.pop("explicit_errors{query_type:range}"),
            lambda m: m.update({"errors{query_type:range}": rate(0, 9_999)}),
            lambda m: m.update(checks=rate(30_000, 30_100)),
            lambda m: m.update(http_req_failed=rate(3, 30_100)),
        ):
            data = summary()
            mutate(data["metrics"])
            self.assertTrue(validation_failures(data))

    def test_a_file_without_classes_keeps_zero_tolerance(self):
        data = summary({"range": 1})
        data["metrics"] = {name: value for name, value in data["metrics"].items()
                           if not name.startswith(("explicit_errors", "wrong_answers", "successful"))}
        self.assertTrue(validation_failures(data))


class ReportTests(unittest.TestCase):
    def report(self, honua=None, geoserver=None):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        metadata = {BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE, "servers": ["honua", "geoserver"], "runs": 1,
                    "tests": {TRACK: {"scenario_duration_seconds": 100, "selected_scenarios": list(SCENARIOS)}}}
        (folder / "benchmark-metadata.json").write_text(json.dumps(metadata))
        for server, errors in (("honua", honua), ("geoserver", geoserver)):
            path = folder / f"{server}-{TRACK}-run1.json"
            path.write_text(json.dumps(summary(errors)))
            self.assertEqual([], integrity_failures(path))
        with contextlib.redirect_stderr(io.StringIO()):
            REPORT["generate_report"](str(folder), str(folder / "report.md"), 1)
        return json.loads((folder / "report.json").read_text()), (folder / "report.md").read_text(), folder

    def ledger(self, report, folder):
        path = folder / "report.json"
        path.write_text(json.dumps(report))
        return LEDGER["compare_report"](path, LEDGER["load_report"](path), "honua", None, 0.02, True)

    def test_errors_within_budget_are_scored_on_successes_and_disclosed(self):
        report, markdown, folder = self.report(geoserver={"range": 6})
        self.assertEqual([], report["invalid_rows"])
        row = report["results"]["geoserver"][TRACK]["range"]
        self.assertEqual({"errors": 6, "requests": 10_000, "rate": 0.0006}, row["explicit_errors"])
        self.assertEqual((99.9, 2.0), (row["rps"], row["p95"]))
        self.assertEqual(0, report["results"]["honua"][TRACK]["range"]["explicit_errors"]["errors"])
        self.assertIn("geoserver 6 of 10,000 (0.06%)", markdown)
        rows = [row for row in self.ledger(report, folder) if row["scenario"] == "range"]
        self.assertTrue(rows)
        self.assertNotIn("error_rate_pct", {row["metric"] for row in rows})
        self.assertTrue(all(row["explicit_errors"]["geoserver"]["errors"] == 6 for row in rows))

    def test_either_server_over_budget_voids_the_row_for_both(self):
        for server in ("honua", "geoserver"):
            with self.subTest(server=server):
                report, markdown, folder = self.report(**{server: {"range": 2730}})
                voided, = report["invalid_rows"]
                reason = f"{server} run1: explicit error rate 27.3% exceeds 0.1%"
                self.assertEqual(("range", [reason]), (voided["scenario"], voided["reasons"]))
                self.assertIn(reason, markdown)
                for name in ("honua", "geoserver"):
                    self.assertEqual({"equality", "like"}, set(report["results"][name][TRACK]))
                rows = [row for row in self.ledger(report, folder) if row["scenario"] == "range"]
                self.assertEqual([("invalid", None, reason)], [(r["status"], r["winner"], r["notes"]) for r in rows])

    def test_no_scored_row_leaves_the_report_invalid(self):
        report, _, _ = self.report(honua=dict.fromkeys(SCENARIOS, 100))
        self.assertFalse(report["valid"])

    def test_ledger_and_publisher_refuse_another_budget_or_missing_counts(self):
        report, _, folder = self.report()
        metadata = json.loads((folder / "benchmark-metadata.json").read_text())
        PUBLISHER["check_reported_errors"](metadata, report)
        for budget in (None, 0.01, 0):
            changed = copy.deepcopy(report)
            changed["run_metadata"][BUDGET_KEY] = budget
            with self.assertRaisesRegex(ValueError, "explicit error budget"):
                self.ledger(changed, folder)
            with self.assertRaisesRegex(ValueError, "explicit error budget"):
                PUBLISHER["check_reported_errors"](metadata, changed)
            with self.assertRaisesRegex(ValueError, "explicit error budget"):
                PUBLISHER["check_reported_errors"]({**metadata, BUDGET_KEY: budget}, report)
        del report["results"]["honua"][TRACK]["like"]["explicit_errors"]
        with self.assertRaisesRegex(ValueError, "no explicit error counts for honua"):
            self.ledger(report, folder)
        with self.assertRaisesRegex(ValueError, "no explicit error counts for honua"):
            PUBLISHER["check_reported_errors"](metadata, report)

    def test_a_voided_level_voids_its_workloads(self):
        void = REPORT["void_over_budget_rows"]
        clean, over = ({1: {"explicit_errors": error_counts(errors, 1000)}} for errors in (0, 270))
        runs = {server: {"concurrent": {"1": dict(clean), "100": dict(level), "workload:1:bbox": dict(clean),
                                        "workload:100:bbox": dict(clean)}}
                for server, level in (("honua", over), ("geoserver", clean))}
        self.assertEqual(["100", "workload:100:bbox"], [row["scenario"] for row in void(runs)])
        for server in runs:
            self.assertEqual({"1", "workload:1:bbox"}, set(runs[server]["concurrent"]))


if __name__ == "__main__":
    unittest.main()
