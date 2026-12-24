"""One explicit-error budget for standard tracks, the loss ledger and publication."""

import ast
import contextlib
import copy
import io
import json
import re
import runpy
import sys
import tempfile
import unittest
from collections import Counter
from functools import partial
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import table_total_evidence
from error_bound import error_bound, lead_survives, leads
from error_budget import (
    BUDGET_KEY,
    MAX_EXPLICIT_ERROR_RATE,
    budget_failure,
    error_counts,
)
from error_disclosure import responsibility
from error_record import require_error_record
from k6_results import (
    budget_failures,
    integrity_failures,
    record_exit_status,
    validation_failures,
)
from ledger_record import require_ledger_record
from run_scores import median_bound, median_scores

REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
REGRESSION = runpy.run_path(str(ROOT / "scripts/check-regression.py"))
LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
PUBLISHER = runpy.run_path(str(ROOT / "scripts/publish-results.py"))
SCENARIOS = ("equality", "range", "like")
TRACK = "wms-filtered"
FIRST_TIMESTAMP = "2026-01-01T00:00:00+00:00"


def rate(true, total):
    return {"passes": true, "fails": total - true, "value": true / total}


def summary(errors=None, *, warmup_errors=0, wrong=0, requests=10_000, scenarios=SCENARIOS, tag_key="query_type"):
    """Build a k6 summary. errors maps a scenario to its explicit errors."""
    errors = errors or {}
    trend = {"avg": 1.0, "med": 1.0, "p(95)": 2.0, "p(99)": 3.0, "min": 0.5, "max": 4.0}
    metrics = {}
    for name in scenarios:
        tag, explicit, bad = f"{{{tag_key}:{name}}}", errors.get(name, 0), wrong if name == "range" else 0
        metrics.update({
            "http_reqs" + tag: {"count": requests, "rate": 1}, "requests_started" + tag: {"count": requests}, "http_req_duration" + tag: {**trend, "p(95)": 900.0},
            "successful_duration" + tag: trend, "http_req_failed" + tag: rate(explicit, requests),
            "errors" + tag: rate(explicit + bad, requests), "explicit_errors" + tag: rate(explicit, requests),
            "wrong_answers" + tag: rate(bad, requests)})
    total, explicit = requests * len(scenarios) + 100, sum(errors.values()) + warmup_errors
    metrics.update({
        "http_reqs": {"count": total, "rate": 1}, "requests_started": {"count": total}, "http_req_duration": trend,
        "successful_duration": trend, "http_req_failed": rate(explicit, total),
        "errors": rate(explicit + wrong, total), "explicit_errors": rate(explicit, total),
        "wrong_answers": rate(wrong, total), "request_timeout_ms": {"value": 25_000, "min": 25_000, "max": 25_000},
        "checks": {"passes": total - explicit - wrong, "fails": explicit + wrong, "value": 1 - (explicit + wrong) / total}})
    return {"metrics": metrics}


class BudgetTests(unittest.TestCase):
    def test_boundary(self):
        self.assertIsNone(budget_failure(error_counts(999, 1_000_000)))
        for requests in (1000, 3000, 7000, 9000, 1_000_000):
            self.assertIsNone(budget_failure(error_counts(requests // 1000, requests)))
        self.assertEqual("1,001 of 1,000,000 (0.1001%) explicit errors, over the budget of 0.1%", budget_failure(error_counts(1001, 1_000_000)))
        self.assertEqual("273 of 1,000 (27.3%) explicit errors, over the budget of 0.1%", budget_failure(error_counts(273, 1000)))

    def test_budget_applies_to_measured_explicit_errors_only(self):
        self.assertEqual([], validation_failures(summary({"range": 10}, warmup_errors=90)))
        self.assertEqual([], budget_failures(summary({"range": 10}, warmup_errors=90)))
        over = summary({"range": 11})
        self.assertEqual([], validation_failures(over))
        self.assertEqual(["11 of 10,000 (0.11%) explicit errors, over the budget of 0.1%: {'query_type': 'range'}"], budget_failures(over))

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
            lambda m: m.pop("requests_started{query_type:range}"),
            lambda m: m.update({"requests_started{query_type:range}": {"count": 9_999}}),
        ):
            data = summary()
            mutate(data["metrics"])
            self.assertTrue(validation_failures(data))

    def test_a_request_without_an_outcome_is_an_explicit_error(self):
        data = summary(requests=1000)
        for tag in ("", "{query_type:range}"):
            data["metrics"]["requests_started" + tag]["count"] += 2
        self.assertEqual([], validation_failures(data))
        scored = REPORT["parse_k6_summary"](data, TRACK, {})[0]["range"]
        self.assertAlmostEqual(1000 / (1000 + 2 * 25_000), scored["error_bound"]["rps"] / scored["rps"])
        self.assertEqual(["2 of 1,002 (0.1996%) explicit errors, over the budget of 0.1%: {'query_type': 'range'}"],
                         budget_failures(data))

        del data["metrics"]["request_timeout_ms"]
        self.assertEqual(["missing timeout of an unfinished request: {'query_type': 'range'}"], validation_failures(data))

    def test_an_error_that_ended_in_the_drain_counts(self):
        data = summary({"range": 11})
        data["metrics"].update({"raster_drain{query_type:range}": rate(11, 10_000),
                                "raster_drain_errors{query_type:range}": {"count": 11}})
        self.assertEqual(1, len(budget_failures(data)))

    def test_only_exit_code_zero_is_accepted(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / f"honua-{TRACK}-run1.json"
        path.write_text(json.dumps(summary()))
        self.assertEqual(["missing k6 exit status"], integrity_failures(path))
        for status in (99, 105, 137):
            record_exit_status(path, status)
            self.assertEqual([f"k6 exited with status {status}"], integrity_failures(path))
        record_exit_status(path, 0)
        self.assertEqual([], integrity_failures(path))
        path.write_text(json.dumps(summary(requests=5000)))
        self.assertEqual(["missing k6 exit status"], integrity_failures(path))

    def test_a_file_without_classes_keeps_zero_tolerance(self):
        data = summary({"range": 1})
        data["metrics"] = {name: value for name, value in data["metrics"].items()
                           if not name.startswith(("explicit_errors", "wrong_answers", "successful"))}
        self.assertTrue(validation_failures(data))


class ErrorBoundTests(unittest.TestCase):
    score = {"rps": 100.0, "p50": 5.0, "p95": 20.0, "p99": 50.0}  # noqa: RUF012

    def test_each_error_is_charged_the_longest_latency(self):
        bound = error_bound(self.score, error_counts(10, 10_010), {"mean": 10, "longest": 1000})
        self.assertAlmostEqual(100 * 100 / 110, bound["rps"])
        self.assertTrue(all(self.score[name] < bound[name] < 1000 for name in ("p50", "p95", "p99")))
        slow = error_bound(self.score, error_counts(50, 100), {"mean": 10, "longest": 1000})
        self.assertEqual([1000] * 3, [slow[name] for name in ("p50", "p95", "p99")])

    def test_direction(self):
        self.assertTrue(lead_survives("rps", (95, 90)) and lead_survives("p95", (8, 9)))
        self.assertFalse(lead_survives("rps", (90, 90)) or lead_survives("p95", (9.1, 9)))

    def test_a_bounded_lead_must_exceed_a_near_tie(self):
        self.assertTrue(leads("rps", (101.9, 100)) and leads("p95", (100, 101.9)))
        self.assertFalse(lead_survives("rps", (101.9, 100)) or lead_survives("p95", (100, 101.9)))
        self.assertTrue(lead_survives("rps", (102.1, 100)) and lead_survives("p95", (100, 102.1)))


class ReportTests(unittest.TestCase):
    def report(self, **errors):
        """Measure each server with its errors by scenario. Honua and GeoServer always take part."""
        servers = {"honua": None, "geoserver": None, **errors}
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        metadata = {BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE, "servers": list(servers), "runs": 1,
                    "tests": {TRACK: {"scenario_duration_seconds": 100, "vus": 10, "selected_scenarios": list(SCENARIOS)}}}
        (folder / "benchmark-metadata.json").write_text(json.dumps(metadata))
        for server, found in servers.items():
            path = folder / f"{server}-{TRACK}-run1.json"
            path.write_text(json.dumps(found if found and "metrics" in found else summary(found)))
            record_exit_status(path, 0)
            self.assertEqual([], integrity_failures(path))
        counted = {"tier": "baseline", "reason": None, "count_policies": {}}
        with (contextlib.redirect_stderr(io.StringIO()),
              patch.object(table_total_evidence, "verify", return_value=counted)):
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

    def test_an_over_budget_server_fails_its_own_cell_and_answers_for_the_row(self):
        for server, other in (("honua", "geoserver"), ("geoserver", "honua")):
            with self.subTest(server=server):
                report, markdown, folder = self.report(**{server: {"range": 2730}})
                reason = "run1: 2,730 of 10,000 (27.3%) explicit errors, over the budget of 0.1%"
                cell, = report["failed_cells"]
                self.assertEqual((server, "range", "failed", [reason]),
                                 tuple(cell[key] for key in ("server", "scenario", "status", "reasons")))
                self.assertEqual({"errors": 2730, "requests": 10_000, "rate": 0.273}, cell["explicit_errors"])
                self.assertNotIn("range", report["results"][server][TRACK])
                self.assertEqual(100, report["results"][other][TRACK]["range"]["rps"])
                verdict, = report["invalid_rows"]
                self.assertEqual(("invalid", [server]), (verdict["verdict"], verdict["responsible"]))
                self.assertIn(f"Invalid rows by responsible server: {server} 1.", markdown)
                rows = [row for row in self.ledger(report, folder) if row["scenario"] == "range"]
                self.assertEqual([("invalid", None, [server], f"{server} {reason}")],
                                 [(r["status"], r["winner"], r["responsible"], r["notes"]) for r in rows])

    def test_both_servers_can_be_responsible(self):
        report, _, _ = self.report(honua={"range": 100}, geoserver={"range": 200})
        self.assertEqual([["geoserver", "honua"]], [row["responsible"] for row in report["invalid_rows"]])

    def test_a_third_server_cannot_erase_the_row_of_the_other_two(self):
        report, _, folder = self.report(qgis={"range": 100})
        self.assertEqual([["geoserver", "qgis"], ["honua", "qgis"]], [row["servers"] for row in report["invalid_rows"]])
        rows = [row for row in self.ledger(report, folder) if row["scenario"] == "range"]
        self.assertEqual({"near-tie"}, {row["status"] for row in rows if row["competitor_server"] == "geoserver"})
        self.assertEqual({"invalid"}, {row["status"] for row in rows if row["competitor_server"] == "qgis"})

    def ledger_file(self, *reports, dedupe="all"):
        paths = []
        for number, report in enumerate(reports):
            path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "report.json"
            path.write_text(json.dumps({**report, "timestamp": FIRST_TIMESTAMP.replace("01T", f"0{number + 1}T")}))
            paths.append(str(path))
        output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        argv = ["ledger", *paths, "--output-dir", str(output), "--dedupe", dedupe, "--include-wins"]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            LEDGER["main"]()
        return json.loads((output / "loss-ledger.json").read_text()), (output / "loss-ledger.md").read_text()

    def test_the_ledger_counts_invalid_rows_by_responsible_server(self):
        report, _, _ = self.report(honua={"range": 100, "like": 100}, geoserver={"like": 100})
        ledger, markdown = self.ledger_file(report)
        self.assertEqual({"geoserver": 1, "honua": 2}, ledger["invalid_by_responsible_server"])
        self.assertIn("Invalid rows by responsible server: geoserver 1, honua 2.", markdown)
        run_id = ledger["rows"][0]["report_id"]

        def check(changed, source=report):
            PUBLISHER["check_packaged_ledger"](
                {"loss-ledger.json": json.dumps(changed).encode(), "report.json": json.dumps({**source, "timestamp": FIRST_TIMESTAMP}).encode()}, run_id)

        check(ledger)
        for field in ("invalid_by_responsible_server", "superseded_invalid_by_responsible_server"):
            with self.assertRaisesRegex(ValueError, "by responsible server"):
                check({key: value for key, value in ledger.items() if key != field})
        for source in (self.report()[0], self.report(geoserver={"range": 100, "like": 100}, honua={"like": 100})[0]):
            with self.assertRaisesRegex(ValueError, "differ from report.json"):
                check(ledger, source)
        with self.assertRaisesRegex(ValueError, "summary totals that differ"):
            check({**ledger, "summary": {**ledger["summary"], "loss": 7}})
        with self.assertRaisesRegex(ValueError, "does not contain the run"):
            check({**ledger, "metadata": {**ledger["metadata"], "reports": ["/results/another/report.json"]}})

    def test_the_rows_of_a_packaged_ledger_must_follow_from_the_report(self):
        report = self.report(honua={"range": 100})[0]
        for dedupe in ("all", "latest"):
            ledger, _ = self.ledger_file(report, dedupe=dedupe)
            run_id = ledger["rows"][0]["report_id"]
            report["timestamp"] = FIRST_TIMESTAMP
            require_ledger_record(ledger, report, run_id)
            for change in (lambda rows: rows[0].update(competitor_value=1), lambda rows: rows[-1].update(status="win"),
                           lambda rows: rows.pop()):
                changed = copy.deepcopy(ledger)
                change(changed["rows"])
                changed["summary"] = dict(Counter(row["status"] for row in changed["rows"]))
                changed["invalid_by_responsible_server"] = responsibility([r for r in changed["rows"] if r["status"] == "invalid"])
                with self.subTest(dedupe=dedupe), self.assertRaisesRegex(ValueError, "rows that differ from report.json"):
                    require_ledger_record(changed, report, run_id)
            with self.assertRaisesRegex(ValueError, "superseded runs"):
                require_ledger_record(ledger, {**report, "superseded_runs": [{"run": "run1"}]}, run_id)

    def test_only_a_newer_report_can_replace_the_rows_of_a_run(self):
        failed, clean = self.report(honua={"range": 100})[0], self.report()[0]
        ledger, _ = self.ledger_file(failed, clean, dedupe="latest")
        run_id = Path(ledger["metadata"]["reports"][0]).parent.name
        failed["timestamp"] = FIRST_TIMESTAMP
        require_ledger_record(ledger, failed, run_id)
        with self.assertRaisesRegex(ValueError, "rows that differ from report.json"):
            require_ledger_record({**ledger, "superseded_invalid_rows": [], "superseded_invalid_by_responsible_server": {}},
                                  failed, run_id)

    def test_the_latest_report_replaces_every_older_row_of_a_comparison(self):
        clean, failed = self.report()[0], self.report(honua={"range": 100})[0]
        for reports, expected in (((clean, failed), {"all"}), ((failed, clean), {"rps", "p50", "p95", "p99"})):
            ledger, markdown = self.ledger_file(*reports, dedupe="latest")
            self.assertEqual(expected, {row["metric"] for row in ledger["rows"] if row["scenario"] == "range"})
            superseded = expected != {"all"}
            self.assertEqual({"honua": 1} if superseded else {}, ledger["superseded_invalid_by_responsible_server"])
            self.assertEqual(["range"] * superseded, [row["scenario"] for row in ledger["superseded_invalid_rows"]])
            self.assertEqual({} if superseded else {"honua": 1}, ledger["invalid_by_responsible_server"])
            self.assertEqual(superseded, "## Superseded Invalid Rows" in markdown)

    def test_a_request_that_both_servers_support_has_no_winner(self):
        report, _, folder = self.report()
        report["response_shape_audits"] = {server: [{"suite": TRACK, "request": "range", "status": 200}]
                                           for server in ("honua", "geoserver")}
        row, = (row for row in self.ledger(report, folder) if row["metric"] == "support")
        self.assertEqual(("supported", None), (row["status"], row["winner"]))
        with_wins, _ = self.ledger_file(report)
        self.assertNotIn("win", with_wins["summary"])
        self.assertEqual(1, with_wins["summary"]["supported"])

    def test_a_lead_within_the_error_bound_has_no_winner(self):
        for server, slower, expected in (("honua", 0.95, "within-error-bound"), ("honua", 0.5, "win"),
                                         ("geoserver", 0.95, "within-error-bound"), ("geoserver", 0.5, "loss")):
            with self.subTest(server=server, slower=slower):
                fast, slow = summary({"range": 10}), summary()
                fast["metrics"]["http_req_duration{query_type:range}"]["max"] = 200.0
                tag = "{query_type:range}"
                for name in ("http_reqs", "requests_started"):
                    slow["metrics"][name + tag]["count"] = int(10_000 * slower)
                for name in ("errors", "explicit_errors", "wrong_answers", "http_req_failed"):
                    slow["metrics"][name + tag] = rate(0, int(10_000 * slower))
                other = "geoserver" if server == "honua" else "honua"
                report, _, folder = self.report(**{server: fast, other: slow})
                row, = (row for row in self.ledger(report, folder) if (row["scenario"], row["metric"]) == ("range", "rps"))
                self.assertEqual(expected, row["status"])
                self.assertEqual(expected == "within-error-bound", row["winner"] is None)

    def test_no_scored_row_leaves_the_report_invalid(self):
        failed = dict.fromkeys(SCENARIOS, 100)
        self.assertTrue(self.report(honua=failed)[0]["valid"])
        self.assertFalse(self.report(honua=failed, geoserver=failed)[0]["valid"])

    def test_ledger_and_publisher_refuse_a_record_that_contradicts_itself(self):
        report, _, folder = self.report(honua={"like": 100}, geoserver={"range": 5})
        metadata = json.loads((folder / "benchmark-metadata.json").read_text())
        name = f"honua-{TRACK}-run1.json"
        over = error_counts(20, 10_000)
        for message, mutate in (
            ("does not list", lambda r: r.pop("invalid_rows")),
            ("does not list", lambda r: r.pop("failed_cells")),
            ("invalid rows that differ", lambda r: r.update(invalid_rows=[])),
            ("no successful k6 exit", lambda r: r["k6_exit_status"].update({name: 105})),
            ("no successful k6 exit", lambda r: r["k6_exit_status"].pop(name)),
            ("covers 2 runs, but 1 were scheduled", lambda r: r.update(runs=2)),
            ("covers 1 runs, but 5 were scheduled", lambda r: r["run_metadata"].update(runs=5)),
            ("for every run", lambda r: (r.update(runs=2), r["run_metadata"].update(runs=2))),
            ("error bound that differs", lambda r: r["results"]["geoserver"][TRACK]["range"].pop("error_bound")),
            ("do not follow", lambda r: r["failed_cells"][0].update(reasons=["run1: slow"])),
            ("no score, failure or recorded reason for honua", lambda r: r.update(failed_cells=[], invalid_rows=[])),
            ("no score, failure or recorded reason for geoserver", lambda r: r["results"]["geoserver"][TRACK].pop("equality")),
            ("unsupported cells that differ", lambda r: r["unsupported_cells"].append(
                {"server": "geoserver", "test": TRACK, "reason": "not run"})),
            ("differ from its runs", lambda r: r["results"]["honua"][TRACK]["range"]["explicit_errors_by_run"].update(run1=over)),
            ("scores rows over", lambda r: r["results"]["honua"][TRACK]["range"].update(
                explicit_errors=over, explicit_errors_by_run={"run1": over})),
        ):
            changed = copy.deepcopy(report)
            mutate(changed)
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    self.ledger(changed, folder)
                with self.assertRaisesRegex(ValueError, message):
                    PUBLISHER["check_reported_errors"](metadata, changed)

    def test_a_headline_value_must_follow_from_its_runs_and_the_schedule(self):
        report, _, _ = self.report(honua={"range": 10})
        for message, field, value in (
            ("medians that differ", "rps", 200.0), ("medians that differ", "rps", None), ("medians that differ", "p95", None),
            ("error rate that differs", "error_rate_pct", 0.0), ("no score for every run", "score_by_run", {}),
            ("error bound that differs", "error_bound", {"rps": 99.9, "p50": 1.0, "p95": 2.0, "p99": 3.0}),
            ("error bound that differs", "error_bound", {"rps": 500, "p50": 0.1, "p95": 0.1, "p99": 0.1}),
            ("no finite score", "p95", {"p95": None}), ("rate that differs from its successes", "rps", {"rps": 200.0}),
            ("measured duration that differs", "rps", {"measured_seconds": 50, "rps": 199.8}),
            ("more scored requests", "rps", {"scored_requests": 20_000, "rps": 200.0}),
            ("fewer scored requests", "rps", {"scored_requests": 9000, "rps": 90.0}),
            ("percentiles out of order", "p50", {"p50": 2.5}),
            ("percentiles out of order", "p99", {"longest_ms": 2.0}),
            ("mean latency over its longest", "p50", {"mean_ms": 1e9}),
            ("more successful time than its clients had", "p50", {"mean_ms": 200.0, "longest_ms": 25_000.0}),
        ):
            changed = copy.deepcopy(report)
            row = changed["results"]["honua"][TRACK]["range"]
            if isinstance(value, dict) and field in ("rps", "p50", "p95", "p99"):
                row["score_by_run"]["run1"].update(value)
                row[field] = value.get(field, row[field])
            else:
                row[field] = value
            with self.subTest(message=message, value=value), self.assertRaisesRegex(ValueError, message):
                require_error_record(changed, "report")

    def test_a_bounded_median_is_never_better_than_the_plain_median(self):
        clean, charged = ({name: value for name in ("rps", "p50", "p95", "p99")} for value in (1.2, 1.3))
        bound = median_bound([clean, charged], [None, charged])
        plain = median_scores([clean, charged])
        self.assertFalse([name for name in plain if leads(name, (bound[name], plain[name]))])

    def test_a_failed_shape_audit_never_hides_a_scored_comparison(self):
        report, _, folder = self.report()
        for statuses in ((200, 503), (503, 200), (503, 503)):
            report["response_shape_audits"] = {server: [{"suite": TRACK, "request": "range", "status": status}]
                                               for server, status in zip(("honua", "geoserver"), statuses, strict=True)}
            metrics = [row["metric"] for row in self.ledger(report, folder) if row["scenario"] == "range"]
            self.assertEqual(["rps", "p50", "p95", "p99"], metrics)

    def test_only_an_unsupported_track_leaves_a_row_to_one_server(self):
        report = {"runs": 1, "run_metadata": {}, "invalid_rows": [], "results": {
            "honua": {"rbac-rls": {"rbac_rls": {"rps": 9.0}}}, "geoserver": {TRACK: {}}}}
        compare = partial(LEDGER["compare_report"], Path("run/report.json"), report, "honua", None, 0.02, True)
        with self.assertRaisesRegex(ValueError, "no unsupported cell for geoserver/rbac-rls/rbac_rls"):
            compare()
        report["unsupported_cells"] = [{"server": "geoserver", "test": "rbac-rls", "reason": "no request"}]
        row, = compare()
        self.assertEqual(("competitor-unsupported", "honua"), (row["status"], row["winner"]))

    def test_the_fixed_scenarios_of_a_track_are_scheduled(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        fixed = ast.literal_eval(re.search(r"FIXED_SCENARIOS = (\{.*\})", script)[1])
        self.assertEqual({track: [scenario["id"] for scenario in REPORT["TEST_DEFINITIONS"][track]["scenarios"]]
                          for track in ("mixed-read-write", "rbac-rls")}, fixed)

    def test_a_failure_without_errors_cannot_relabel_a_loss(self):
        report, _, folder = self.report()
        row = report["results"]["geoserver"][TRACK].pop("range")
        cell = {"test": TRACK, "scenario": "range", "server": "geoserver", "status": "failed", "reasons": ["run1: refused"],
                **{key: row[key] for key in ("explicit_errors", "explicit_errors_by_run")}}
        report.update(failed_cells=[cell], invalid_rows=REPORT["invalid_rows"](report["results"], [cell]))
        with self.assertRaisesRegex(ValueError, "do not follow from their explicit error counts"):
            self.ledger(report, folder)

    def test_the_tables_print_failures_and_bounded_values(self):
        cheap = summary({"range": 10})
        cheap["metrics"]["http_req_duration{query_type:range}"]["max"] = 200.0
        slow = summary(requests=9500)
        _, markdown, _ = self.report(honua=cheap, geoserver=slow)
        self.assertIn("99.9 (bounded 83.2, no lead over geoserver)", markdown)
        self.assertIn("honua 10 of 10,000 (0.1%) (bounded to 83.2 req/s", markdown)
        for failed in ({"honua": {"range": 2730}}, {"honua": dict.fromkeys(SCENARIOS, 2730), "geoserver": dict.fromkeys(SCENARIOS, 11)}):
            _, markdown, _ = self.report(**failed)
            self.assertIn("failed (2,730 of 10,000, 27.3%)", markdown)

    def test_a_regression_baseline_keeps_its_errors_within_the_budget(self):
        rates = {"errors.rate": 0.0005, "http_req_failed.rate": 0.0005}
        for extra, usable in (({BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE}, True), ({}, False), ({BUDGET_KEY: 0.01}, False),
                              ({BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE, "valid": False}, False)):
            self.assertEqual(usable, REGRESSION["usable_baseline"]({"metrics": {TRACK: rates}, **extra}))
        self.assertFalse(REGRESSION["usable_baseline"]({BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE, "metrics": {TRACK: {}}}))

    def test_the_regression_gate_scores_successes(self):
        data = summary({"range": 10})["metrics"]
        data["http_req_duration"] = {**data["http_req_duration"], "p(95)": 900.0}
        scored = REGRESSION["successful_traffic"](data)
        self.assertEqual(2.0, scored["http_req_duration"]["p(95)"])
        self.assertAlmostEqual(1 - 10 / 30_100, scored["http_reqs"]["rate"])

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

    def test_a_failed_level_fails_its_workloads_for_that_server(self):
        clean, over = ({"run1": {"explicit_errors": error_counts(errors, 1000)}} for errors in (0, 270))
        runs = {server: {"concurrent": {"1": dict(clean), "100": dict(level), "workload:1:bbox": dict(clean),
                                        "workload:100:bbox": dict(clean)}}
                for server, level in (("honua", over), ("geoserver", clean))}
        cells = REPORT["take_failed_cells"](runs)
        self.assertEqual([("honua", "100"), ("honua", "workload:100:bbox")], [(c["server"], c["scenario"]) for c in cells])
        self.assertEqual({"1", "workload:1:bbox"}, set(runs["honua"]["concurrent"]))
        self.assertEqual(4, len(runs["geoserver"]["concurrent"]))


if __name__ == "__main__":
    unittest.main()
