"""The workloads of a concurrency level share its clients, so the errors of one can speed up another."""

import copy
import runpy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from error_budget import error_counts
from error_disclosure import disclosure_lines, metric_cells
from error_record import require_error_record
from k6_results import validation_failures

REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
EXACT = {"OgcFeatures__NumberMatchedPolicy": "Exact", "Wfs20__NumberMatchedPolicy": "Exact"}
REQUESTS = {"bbox": 40_000, "equality": 60_000}


def rate(true, total):
    return {"passes": true, "fails": total - true, "value": true / total}


def summary(errors):
    """Build one level of ten clients. errors maps a workload to its explicit errors."""
    trend = {"avg": 5.0, "med": 5.0, "p(95)": 8.0, "p(99)": 9.0, "min": 1.0, "max": 400.0}
    level = (sum(errors.values()), sum(REQUESTS.values()))
    rows = {"": level, "{concurrency:10}": level, **{
        f"{{concurrency:10,workload:{name}}}": (errors.get(name, 0), count) for name, count in REQUESTS.items()}}
    metrics = {"checks": rate(level[1] - level[0], level[1])}
    for tag, (found, total) in rows.items():
        metrics.update({f"http_reqs{tag}": {"count": total, "rate": 1}, f"requests_started{tag}": {"count": total},
                        f"successful_duration{tag}": trend, f"wrong_answers{tag}": rate(0, total),
                        f"http_req_duration{tag}": {**trend, "max": 20.0} if "workload" in tag else trend,
                        **{f"{name}{tag}": rate(found, total) for name in ("errors", "explicit_errors", "http_req_failed")}})
    return {"metrics": metrics}


def report(**errors):
    entry = {"scenario_duration_seconds": 100, "concurrent_levels": ["10"], "concurrent_workloads": list(REQUESTS)}
    metadata = {"servers": list(errors), "runs": 1, "verified_table_total_reuse": {"tier": "baseline", "count_policies": EXACT}, "tests": {"concurrent": entry}}
    raw = {server: {"concurrent": {scenario: {"run1": row} for scenario, row in
                                   REPORT["parse_k6_summary"](summary(found), "concurrent", metadata)[0].items()}}
           for server, found in errors.items()}
    failed = REPORT["take_failed_cells"](raw)
    results = REPORT["aggregate_runs"](raw)
    return {"runs": 1, "run_metadata": metadata, "results": results, "failed_cells": failed, "unsupported_cells": [],
            "invalid_rows": REPORT["invalid_rows"](results, failed),
            "k6_exit_status": {f"{server}-concurrent-run1.json": 0 for server in errors}}


class ErrorPoolTests(unittest.TestCase):
    def test_a_workload_is_charged_with_the_errors_and_longest_latency_of_its_level(self):
        found = report(honua={"equality": 90}, geoserver={})
        require_error_record(found, "report")
        row = found["results"]["honua"]["concurrent"]["workload:10:bbox"]
        self.assertEqual(0, row["explicit_errors"]["errors"])
        self.assertEqual(error_counts(90, 100_000), row["level_errors"])
        self.assertAlmostEqual(400 * 40_000 * 5 / (40_000 * 5 + 90 * 400), row["error_bound"]["rps"], places=3)
        self.assertNotIn("error_bound", found["results"]["geoserver"]["concurrent"]["workload:10:bbox"])
        self.assertIn("- `concurrent/workload:10:bbox`: honua 0 of 40,000 (0%), its whole level 90 of 100,000 (0.09%) (bounded to 339.0 req/s",
                      "\n".join(disclosure_lines(found["results"], [])))

    def test_a_workload_lead_that_the_level_errors_can_explain_has_no_winner(self):
        found = report(honua={"equality": 90}, geoserver={})
        for scenario in found["results"]["geoserver"]["concurrent"].values():
            scenario["rps"] *= 0.9
        rows = {row["scenario"]: row for row in LEDGER["compare_report"](Path("run/report.json"), found, "honua", None, 0.02, True)
                if row["metric"] == "rps"}
        row = rows["workload:10:bbox"]
        self.assertEqual(("within-error-bound", None), (row["status"], row["winner"]))
        self.assertIn("on its concurrency level", row["notes"])
        self.assertEqual(90, row["explicit_errors"]["honua"]["errors"])

    def test_the_record_must_tie_each_workload_to_its_level(self):
        found = report(honua={"equality": 90}, geoserver={})
        workload = ("honua", "concurrent", "workload:10:bbox")
        for message, field, value in (
            ("differ from its level", "level_errors_by_run", {"run1": error_counts(0, 100_000)}),
            ("no explicit error counts of its whole level", "level_errors", None),
            ("error bound that differs", "error_bound", {"rps": 1}),
            ("longest latency that differs from its level", "score_by_run", None),
        ):
            changed = copy.deepcopy(found)
            server, test, scenario = workload
            row = changed["results"][server][test][scenario]
            row[field] = value or {"run1": {**row["score_by_run"]["run1"], "longest_ms": 500.0}} if field == "score_by_run" else value
            if field == "level_errors_by_run":
                row["level_errors"] = value["run1"]
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                require_error_record(changed, "report")

    def test_a_failed_level_accounts_for_its_workloads(self):
        found = report(honua={"equality": 270}, geoserver={})
        require_error_record(found, "report")
        cells = {cell["scenario"]: cell for cell in found["failed_cells"]}
        self.assertEqual({"10", "workload:10:bbox", "workload:10:equality"}, set(cells))
        self.assertEqual(["level 10, run1: 270 of 100,000 (0.27%) explicit errors, over the budget of 0.1%"],
                         cells["workload:10:bbox"]["reasons"])
        own, shared = cells["workload:10:equality"]["reasons"]
        self.assertTrue(own.startswith("run1: 270 of 60,000") and shared.startswith("level 10, run1: 270 of 100,000"))
        self.assertEqual(["failed with its level", None], metric_cells({"honua": cells["workload:10:bbox"], "geoserver": {}}, "rps"))

    def test_a_workload_without_its_level_is_refused(self):
        data = summary({})
        data["metrics"] = {name: value for name, value in data["metrics"].items() if "{concurrency:10}" not in name}
        self.assertIn("missing outcome counts of all clients: {'concurrency': '10', 'workload': 'bbox'}", validation_failures(data))


if __name__ == "__main__":
    unittest.main()
