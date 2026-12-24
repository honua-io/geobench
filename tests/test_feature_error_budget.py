"""The explicit-error budget in feature campaign windows, attempts, reports and publication."""

import contextlib
import copy
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import feature_evidence as evidence
import feature_samples
import test_feature_windows as windows
from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE
from feature_contract import MODES
from feature_error_budget import failed_cells_by_scenario, over_budget

RUNNER = runpy.run_path(str(ROOT / "scripts/run-feature-campaign.py"))
PUBLISHER = runpy.run_path(str(ROOT / "scripts/publish-results.py"))
VALID, EXPLICIT, WRONG = "valid", "explicit", "wrong"


def request(outcome, phase, request_id="equality"):
    tags = {"request": request_id, "phase": phase, "scenario": "feature"}
    done = {**tags, "valid": str(outcome == VALID).lower()}
    points = [("feature_started", 1, tags), ("feature_completed", 1, done), ("feature_invalid", int(outcome != VALID), done),
              ("feature_explicit_error", int(outcome == EXPLICIT), done)]
    if outcome == WRONG:
        points.append(("feature_wrong_answer", 1, done))
    if phase != "drain":
        points.append(("feature_latency", 5 if outcome == VALID else 30_000, done))
    return "".join(json.dumps({"type": "Point", "metric": name, "data": {"value": value, "tags": tag}}) + "\n"
                   for name, value, tag in points)


def stream(phase, *, valid=0, explicit=0, wrong=0):
    return request(VALID, phase) * valid + request(EXPLICIT, phase) * explicit + request(WRONG, phase) * wrong


class FeatureErrorBudgetTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plan = {"mode": "diagnostic", "protocol": "ogc", "corpus_key": "v1", "profile": "test", "binding": "b",
                     "repetitions": 1, "warmup": 10, "measurement": 10, "servers": ["honua", "geoserver"],
                     "scenarios": ["equality", "mixed:vus:100"], BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE,
                     "corpus": {"requests": [{"id": "equality"}], "mixed": ["equality"]}}

    def window(self, body, phase="measurement", plan=None):
        path = self.folder / "points.jsonl"
        path.write_text(body)
        return feature_samples.summarize_phase(path, plan or self.plan, "equality", phase)

    def test_explicit_errors_leave_throughput_and_latency_to_successes(self):
        row = self.window(stream("measurement", valid=1999, explicit=1))
        self.assertEqual([], row["failures"])
        self.assertEqual((199.9, 5), (row["throughput"], row["latency_ms"]["p99"]))
        self.assertEqual({"errors": 1, "requests": 2000, "rate": 0.0005}, row["explicit_errors"])
        self.assertIsNone(over_budget(row))
        self.assertAlmostEqual(199.9 * 1999 * 5 / (1999 * 5 + 30_000), row["error_bound"]["throughput"])
        self.assertEqual((5, 5), (row["error_bound"]["p50"], row["error_bound"]["p99"]))

    def test_boundary(self):
        for valid, expected in ((1000, None), (999, None), (998, "1 of 999 (0.1001%) explicit errors, over the budget of 0.1%")):
            self.assertEqual(expected, over_budget(self.window(stream("measurement", valid=valid, explicit=1))))

    def test_a_request_counts_where_it_started_and_a_wrong_answer_is_always_fatal(self):
        warm = self.window(stream("warmup", explicit=5), "warmup")
        self.assertEqual([], warm["failures"])
        drained = self.window(stream("measurement", valid=10) + stream("drain", explicit=3, valid=2))
        self.assertEqual(([], 3, 15), (drained["failures"], *(drained["explicit_errors"][k] for k in ("errors", "requests"))))
        self.assertEqual(1, drained["throughput"])
        self.assertTrue(over_budget(drained))
        self.assertEqual([], self.window(stream("drain", explicit=3))["failures"])
        for phase, body in (("warmup", stream("warmup", valid=5000, wrong=1)),
                            ("measurement", stream("measurement", valid=5000, wrong=1)),
                            ("measurement", stream("measurement", valid=5000, explicit=1) + stream("drain", wrong=1))):
            self.assertIn("invalid responses or cancelled requests", self.window(body, phase)["failures"])

    def test_a_campaign_or_stream_without_the_budget_keeps_zero_tolerance(self):
        plan = {key: value for key, value in self.plan.items() if key != BUDGET_KEY}
        self.assertTrue(self.window(stream("measurement", valid=5000, explicit=1), plan=plan)["failures"])
        body = "".join(line + "\n" for line in stream("measurement", valid=5).splitlines() if "explicit" not in line)
        self.assertEqual([], self.window(body, plan=plan)["failures"])
        self.assertEqual(["missing explicit error classification"], self.window(body)["failures"])
        with self.assertRaisesRegex(ValueError, "explicit error budget is 0.01"):
            self.window(body, plan={**plan, BUDGET_KEY: 0.01})

    def test_inconsistent_classes_are_refused(self):
        body = stream("measurement", valid=5, wrong=1)
        for changed in (body.replace('"feature_wrong_answer"', '"feature_other"'),
                        body + stream("measurement", explicit=1).splitlines()[3] + "\n"):
            with self.assertRaisesRegex(ValueError, "Inconsistent error classes"):
                self.window(changed)

    def execute(self, server, bodies):
        attempt = {"id": f"pair1-{server}", "server": server, "repetition": 1, "status": "passed", "rows": {},
                   "database_fingerprint": "f", "response_contract": ["c"]}

        def k6(_config, label):
            path = self.folder / f"{label}.jsonl"
            path.write_text(bodies.get(label, stream(label.rsplit("-", 1)[1], valid=100)))
            return path, []

        with contextlib.redirect_stdout(io.StringIO()):
            RUNNER["execute_windows"](self.folder, self.plan, attempt, {}, k6, SimpleNamespace(), 100, lambda: None)
        return attempt

    def campaign(self, **bodies):
        attempts = [self.execute(server, bodies.get(server, {})) for server in self.plan["servers"]]
        with patch.object(evidence, "_check_attempt", return_value=([], [], {})):
            result = evidence.report(self.folder, self.plan, attempts)
        return result, (self.folder / "report.md").read_text()

    def test_an_over_budget_server_fails_its_cell_and_the_other_measurement_stands(self):
        self.plan["scenarios"].reverse()
        self.plan["corpus"]["mixed"] = ["equality"]
        overload = {"mixed:vus:100-warmup": stream("warmup", explicit=50),
                    "mixed:vus:100-measurement": stream("measurement", valid=727, explicit=273)}
        for server in self.plan["servers"]:
            with self.subTest(server=server):
                result, markdown = self.campaign(**{server: overload})
                self.assertTrue(result["valid"])
                other = next(name for name in self.plan["servers"] if name != server)
                cells = result["scenarios"]["mixed:vus:100"]
                self.assertEqual(("failed", {"errors": 273, "requests": 1000, "rate": 0.273}),
                                 (cells[server]["status"], cells[server]["explicit_errors"]))
                self.assertEqual(10, cells[other]["summary_of_repetitions"]["throughput"]["median"])
                self.assertEqual({"equality"}, {pair["scenario"] for pair in result["paired_ratios"]})
                reason = "repetition 1: 273 of 1,000 (27.3%) explicit errors, over the budget of 0.1%"
                verdict, = result["invalid_rows"]
                self.assertEqual(("mixed:vus:100", "invalid", [server], [f"{server} {reason}"]),
                                 tuple(verdict[key] for key in ("scenario", "verdict", "responsible", "reasons")))
                self.assertIn(reason, markdown)
                self.assertIn(f"Invalid rows by responsible server: {server} 1.", markdown)
                PUBLISHER["check_feature_errors"](self.plan, result)

    def test_a_server_without_any_success_fails_only_that_scenario(self):
        result, _ = self.campaign(geoserver={"mixed:vus:100-measurement": stream("measurement", explicit=50)})
        self.assertEqual((["mixed:vus:100"], True), ([row["scenario"] for row in result["invalid_rows"]], result["valid"]))

    def test_a_lead_within_the_error_bound_is_withheld(self):
        slower = stream("measurement", valid=1950)
        for errors, expected in ((1, {"equality": ["throughput"]}), (0, {})):
            result, markdown = self.campaign(
                honua={"equality-measurement": stream("measurement", valid=1999, explicit=errors)},
                geoserver={"equality-measurement": slower})
            self.assertEqual(expected, result["leads_within_error_bound"])
            PUBLISHER["check_feature_errors"](self.plan, result)
            if expected:
                with self.assertRaisesRegex(ValueError, "leads within the error bound that differ"):
                    PUBLISHER["check_feature_errors"](self.plan, {**result, "leads_within_error_bound": {}})
                bound = result["scenarios"]["equality"]["honua"]["repetitions"][0].pop("error_bound")
                better = {**bound, "throughput": 10 * bound["throughput"]}
                result["scenarios"]["equality"]["honua"]["repetitions"][0]["error_bound"] = better
                with self.assertRaisesRegex(ValueError, "error bound that differs from its errors and latencies"):
                    PUBLISHER["check_feature_errors"](self.plan, result)
                del result["scenarios"]["equality"]["honua"]["repetitions"][0]["error_bound"]
                with self.assertRaisesRegex(ValueError, "error bound that differs from its errors and latencies for honua/equality"):
                    PUBLISHER["check_feature_errors"](self.plan, result)
            self.assertEqual(bool(errors), "no lead in `equality` for throughput" in markdown)

    def test_a_wrong_answer_still_stops_the_attempt(self):
        for phase in ("warmup", "measurement"):
            with self.assertRaisesRegex(ValueError, "failed: .*invalid responses"):
                self.execute("honua", {f"equality-{phase}": stream(phase, valid=5000, wrong=1)})

    def test_disclosure_and_publication(self):
        result, markdown = self.campaign(geoserver={"equality-measurement": stream("measurement", valid=1999, explicit=1)})
        self.assertIn("geoserver 1 of 2,000 (0.05%)", markdown)
        servers = result["scenarios"]["equality"]
        self.assertEqual([0, 1], [servers[name]["explicit_errors"]["errors"] for name in ("honua", "geoserver")])
        check = PUBLISHER["check_feature_errors"]
        check(self.plan, result)
        for budget in (None, 0.01):
            with self.assertRaisesRegex(ValueError, "explicit error budget"):
                check({**self.plan, BUDGET_KEY: budget}, result)
            with self.assertRaisesRegex(ValueError, "explicit error budget"):
                check(self.plan, {**result, BUDGET_KEY: budget})
        missing = copy.deepcopy(result)
        del missing["scenarios"]["equality"]["honua"]["explicit_errors"]
        with self.assertRaisesRegex(ValueError, "no explicit error counts for honua/equality"):
            check(self.plan, missing)
        contradictory = copy.deepcopy(result)
        contradictory["scenarios"]["equality"]["honua"]["repetitions"] = []
        with self.assertRaisesRegex(ValueError, "for every repetition for honua/equality"):
            check(self.plan, contradictory)
        with self.assertRaisesRegex(ValueError, "account for every scenario"):
            check(self.plan, {key: value for key, value in result.items() if key != "invalid_rows"})
        with self.assertRaisesRegex(ValueError, "differ from its attempts"):
            check(self.plan, {**result, "invalid_rows": [{}]})
        del missing["scenarios"]["equality"]
        with self.assertRaisesRegex(ValueError, "account for every scenario"):
            check(self.plan, missing)

    def test_the_displayed_repetitions_must_be_the_measured_ones(self):
        result, _ = self.campaign()
        cell = result["scenarios"]["equality"]["honua"]
        summary = cell["summary_of_repetitions"]
        cell["summary_of_repetitions"] = {**summary, "throughput": {**summary["throughput"], "median": 99}}
        with self.assertRaisesRegex(ValueError, "summary that differs from its repetitions for honua/equality"):
            PUBLISHER["check_feature_errors"](self.plan, result)
        cell["repetitions"][0]["repetition"] = 2
        cell["summary_of_repetitions"] = summary
        with self.assertRaisesRegex(ValueError, "repetitions that differ from its attempts for honua/equality"):
            PUBLISHER["check_feature_errors"](self.plan, json.loads(json.dumps(result)))

    def test_publication_derives_every_score_from_the_values_of_its_repetition(self):
        result, _ = self.campaign(honua={"equality-measurement": stream("measurement", valid=1999, explicit=1)})
        plain = self.campaign()[0]
        bound = result["scenarios"]["equality"]["honua"]["repetitions"][0]["error_bound"]
        latency = {"p50": 5, "p95": 5, "p99": 5}
        for reason, report, changes in (
                ("error bound that differs", result, {"error_bound": {"throughput": 199.9, **latency}}),
                ("error bound that differs", result, {"error_bound": {**bound, "p99": 6}}),
                ("latency sum or longest latency", result, {"latency_sum_ms": 5e6}),
                ("latency sum or longest latency", result, {"longest_ms": 4}),
                ("error bound without explicit errors", plain, {"error_bound": bound}),
                ("throughput that differs", plain, {"throughput": 50}),
                ("wrong answers or failures", plain, {"wrong_answers": 50}),
                ("wrong answers or failures", plain, {"failures": ["invalid"]}),
                ("differ from its outcome counts", plain, {"counts": {"measurement": 99}}),
                ("no successes", plain, {"requests": {}}),
                ("percentiles out of order", plain, {"latency_ms": {**latency, "p95": 4}})):
            changed = json.loads(json.dumps(report))
            for row in (changed["scenarios"]["equality"]["honua"]["repetitions"][0], changed["attempts"][0]["rows"]["equality"]):
                row.update(changes)
            with self.subTest(reason=reason, changes=changes), self.assertRaisesRegex(ValueError, f"{reason}.* for honua/equality"):
                PUBLISHER["check_feature_errors"](self.plan, changed)
        plain["paired_ratios"][0]["honua_over_geoserver_throughput"] *= 50
        with self.assertRaisesRegex(ValueError, "paired ratios that differ"):
            PUBLISHER["check_feature_errors"](self.plan, plain)

    def test_publication_refuses_a_score_over_the_budget(self):
        result, _ = self.campaign(honua={"equality-measurement": stream("measurement", valid=998, explicit=1)})
        rows = result["attempts"][0]["rows"]["equality"]
        result["scenarios"]["equality"]["honua"] = {"repetitions": [rows], "explicit_errors": rows["explicit_errors"]}
        with self.assertRaisesRegex(ValueError, "score over the explicit error budget for honua/equality"):
            PUBLISHER["check_feature_errors"](self.plan, result)

    def test_nothing_is_valid_when_every_cell_failed(self):
        overload = {f"{name}-measurement": stream("measurement", explicit=9) for name in self.plan["scenarios"]}
        self.assertTrue(self.campaign(honua=overload)[0]["valid"])
        self.assertFalse(self.campaign(honua=overload, geoserver=overload)[0]["valid"])


class WindowReplayTests(windows.FeatureReplayFixture, unittest.TestCase):
    def replay(self, protocol, outcome):
        plain, seen = windows.sample, []

        def classified(request_id, phase, **options):
            seen.append(request_id)
            failed = len(seen) % 102 == 50
            body = plain(request_id, phase, invalid=failed, **options)
            tags = {"request": request_id, "phase": "drain" if options.get("drain") else phase, "scenario": "feature",
                    "valid": str(not failed).lower()}
            for metric, value in (("feature_explicit_error", int(failed and outcome == EXPLICIT)),
                                  ("feature_wrong_answer", int(failed and outcome == WRONG))):
                body += json.dumps({"type": "Point", "metric": metric, "data": {"value": value, "tags": tags}}) + "\n"
            return body

        with (patch.object(windows, "sample", classified),
              patch.dict(MODES["comparison"], {BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE})):
            self.setup_workload(protocol, "v1")
            self.rehash()
            return evidence.replay_recorded_attempt(self.directory, self.plan, self.attempt)

    def test_replay_accepts_explicit_errors_and_leaves_the_budget_to_the_report(self):
        for protocol in ("ogc", "gsr"):
            with self.subTest(protocol=protocol):
                self.assertEqual({}, self.replay(protocol, EXPLICIT))
                self.assertEqual(set(self.plan["scenarios"]),
                                 set(failed_cells_by_scenario(self.plan, [self.attempt])))

    def test_replay_refuses_a_wrong_answer(self):
        with self.assertRaisesRegex(ValueError, "Warmup failed"):
            self.replay("ogc", WRONG)


if __name__ == "__main__":
    unittest.main()
