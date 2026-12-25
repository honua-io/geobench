"""The regression gate finds slower rows, and its baseline is the median of several campaigns."""

import contextlib
import copy
import io
import json
import re
import runpy
import statistics
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE
from k6_results import record_exit_status
from regression_metrics import campaign_medians, campaign_statistics, cpu_medians, median_statistics

GATE = runpy.run_path(str(ROOT / "scripts/check-regression.py"))
RECORDER = runpy.run_path(str(ROOT / "scripts/record-baseline.py"))
TESTS = ("attribute-filter", "spatial-bbox", "concurrent")
ROWS = {"attribute-filter": ("query_type", ("equality", "range", "like")),
        "spatial-bbox": ("bbox_size", ("small", "medium", "large")),
        "concurrent": ("concurrency", (1, 10, 50, 100))}
LEVEL_LATENCY = {1: 7.0, 10: 40.0, 50: 230.0, 100: 500.0}
BASELINE = ROOT / "results/baselines/honua-baseline.json"
# Three workflow runs of three repetitions each, all of one server image.
IDENTICAL_IMAGE_RUNS = ROOT / "tests/fixtures/identical-image-concurrent-runs.json"
THRESHOLD = 0.20
DISTURBED_BASELINE_CAMPAIGNS = ["51683455876"]


def latency(median):
    return {"med": median, "p(95)": median * 1.5, "p(99)": median * 1.8, "avg": median, "max": median * 3}


def rate(failed, requests):
    return {"passes": failed, "fails": requests - failed, "value": failed / requests}


def outcome(median, requests=10_000, failed=0):
    return {"http_reqs": {"count": requests, "rate": 3000 / median}, "http_req_duration": latency(median),
            "successful_duration": latency(median), "requests_started": {"count": requests},
            "errors": rate(failed, requests), "explicit_errors": rate(failed, requests),
            "http_req_failed": rate(failed, requests), "wrong_answers": rate(0, requests)}


def summary(test, *, slowdown=None, mixed=100.0, failed=0):
    """One k6 summary. slowdown maps a row to the factor of its latency."""
    tag, rows = ROWS[test]
    metrics = outcome(mixed, 100_000, failed)
    metrics["checks"] = {"passes": 100_000 - failed, "fails": failed, "value": 1 - failed / 100_000}
    for row in rows:
        median = LEVEL_LATENCY.get(row, 30.0) * (slowdown or {}).get(row, 1)
        metrics.update({f"{name}{{{tag}:{row}}}": value for name, value in outcome(median, failed=failed).items()})
    return {"metrics": metrics}


class Campaign:
    def __init__(self, root, name="campaign", *, image="image@sha256:1", commit="a" * 40, dirty=False, cold=(1100, 33), cpu="fast", **concurrent):
        self.directory = Path(root) / name
        self.directory.mkdir()
        for test in TESTS:
            for run in range(1, 4):
                path = self.directory / f"honua-{test}-run{run}.json"
                path.write_text(json.dumps(summary(test, **(concurrent if test == "concurrent" else {}))))
                record_exit_status(path, 0)
        self.write("benchmark-metadata.json", {"run_nonce": name, "runs": 3, "server_images": {"honua": image}, "tests": {
            "attribute-filter": {"selected_scenarios": ["equality", "range", "like"]},
            "spatial-bbox": {"selected_scenarios": ["small", "medium", "large"]}, "concurrent": {}}})
        self.write("honua-runtime.json", {"captured_at": "now", "geobench_commit": commit, "geobench_dirty": dirty,
                                          "dataset_sha256": "d", "host": {"cpu_model": cpu}, "services": {"honua": {"image_id": image}}})
        self.write("honua-cold-start.json", {"cold_start_healthy": {"median_ms": cold[0]},
                                             "cold_start_first_request": {"median_ms": cold[1]}})

    def write(self, name, value):
        (self.directory / name).write_text(json.dumps(value))


class TemporaryDirectoryCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))


class GateTests(TemporaryDirectoryCase):
    def setUp(self):
        super().setUp()
        normal = Campaign(self.root, "baseline")
        self.baseline = {"valid": True, BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE,
                         "metrics": campaign_statistics(normal.directory, "honua", TESTS),
                         "cold_start": {"cold_start_healthy.median_ms": 1100, "cold_start_first_request.median_ms": 33}}

    def check(self, campaign, baseline=None):
        path = self.root / "baseline.json"
        path.write_text(json.dumps(baseline or self.baseline))
        output = io.StringIO()
        arguments = ["check-regression.py", "--results-dir", str(campaign.directory), "--baseline", str(path),
                     "--expected-runs", "3", "--cold-start", str(campaign.directory / "honua-cold-start.json")]
        with patch.object(sys, "argv", arguments), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            return GATE["main"](), output.getvalue()

    def edit_runs(self, campaign, change, runs=(1, 2, 3)):
        for run in runs:
            path = campaign.directory / f"honua-concurrent-run{run}.json"
            document = json.loads(path.read_text())
            change(document["metrics"])
            path.write_text(json.dumps(document))
            record_exit_status(path, 0)

    def test_the_same_results_pass_at_every_level(self):
        status, output = self.check(Campaign(self.root))
        self.assertEqual(0, status, output)
        for level in LEVEL_LATENCY:
            self.assertIn(f"honua/concurrent{{concurrency:{level}}} http_req_duration.med", output)

    def test_a_slowdown_of_a_quarter_at_any_one_level_fails(self):
        for level in LEVEL_LATENCY:
            with self.subTest(level=level):
                status, output = self.check(Campaign(self.root, f"slow{level}", slowdown={level: 1.25}))
                self.assertEqual(1, status)
                failed = [line for line in output.splitlines() if line.startswith("  REGRESSION")]
                for statistic in ("http_req_duration.med", "http_req_duration.p(95)", "http_req_duration.p(99)"):
                    self.assertTrue(any(statistic in line for line in failed), output)
                self.assertTrue(all(f"{{concurrency:{level}}}" in line for line in failed), failed)

    def test_a_lower_request_rate_alone_fails(self):
        campaign = Campaign(self.root)
        self.edit_runs(campaign, lambda metrics: metrics["http_reqs{concurrency:50}"].update(
            rate=metrics["http_reqs{concurrency:50}"]["rate"] * 0.75))
        status, output = self.check(campaign)
        self.assertEqual(1, status)
        self.assertIn("REGRESSION honua/concurrent{concurrency:50} http_reqs.rate", output)
        self.assertIn("1 regression(s)", output)

    def test_latency_is_judged_on_successful_requests(self):
        campaign = Campaign(self.root)
        self.edit_runs(campaign, lambda metrics: metrics.update({"successful_duration{concurrency:50}": latency(230 * 1.25)}))
        status, output = self.check(campaign)
        self.assertEqual(1, status)
        self.assertIn("REGRESSION honua/concurrent{concurrency:50} http_req_duration.med", output)

    def test_a_run_without_a_level_a_statistic_or_a_repetition_fails(self):
        def without_level(metrics):
            for name in [name for name in metrics if name.endswith("{concurrency:50}")]:
                del metrics[name]

        def without_statistic(metrics):
            del metrics["successful_duration{concurrency:50}"]["p(99)"]

        for change, message in ((without_level, "runs without the same measured rows"),
                                (without_statistic, "concurrent{concurrency:50} http_req_duration.p(99)")):
            with self.subTest(change=change.__name__):
                campaign = Campaign(self.root, change.__name__)
                self.edit_runs(campaign, change, runs=(1,))
                status, output = self.check(campaign)
                self.assertEqual(1, status)
                self.assertRegex(output, "MISSING .*" + re.escape(message))
        campaign = Campaign(self.root, "short")
        (campaign.directory / "honua-concurrent-run3.json").unlink()
        status, output = self.check(campaign)
        self.assertEqual(1, status)
        self.assertIn("expected 3 result files, found 2", output)

    def test_a_regression_that_the_mixed_median_hides_fails(self):
        hidden = Campaign(self.root, slowdown={100: 1.5}, mixed=100.0)
        path = hidden.directory / "honua-concurrent-run1.json"
        self.assertEqual(100.0, json.loads(path.read_text())["metrics"]["http_req_duration"]["med"])
        status, output = self.check(hidden)
        self.assertEqual(1, status)
        self.assertIn("REGRESSION honua/concurrent{concurrency:100} http_req_duration.med", output)

    def test_a_mixed_median_that_moves_alone_does_not_fail(self):
        status, output = self.check(Campaign(self.root, mixed=140.0))
        self.assertEqual(0, status, output)

    def test_rows_and_statistics_without_a_counterpart_fail(self):
        for change in ("row", "extra", "value", "cold_start"):
            baseline = copy.deepcopy(self.baseline)
            if change == "row":
                del baseline["metrics"]["concurrent{concurrency:50}"]
            elif change == "extra":
                baseline["metrics"]["concurrent{concurrency:200}"] = baseline["metrics"]["concurrent{concurrency:50}"]
            elif change == "value":
                del baseline["metrics"]["concurrent{concurrency:50}"]["http_req_duration.med"]
            else:
                del baseline["cold_start"]
            with self.subTest(change=change):
                status, output = self.check(Campaign(self.root, change), baseline)
                self.assertEqual(1, status)
                self.assertIn("UNCOMPARED", output)

    def test_a_run_is_compared_with_campaigns_on_its_own_cpu_model(self):
        everywhere = dict.fromkeys(LEVEL_LATENCY, 1.3)
        slow = Campaign(self.root, "slow", cpu="slow", slowdown=everywhere)
        baseline = {**self.baseline, "by_cpu_model": {"slow": {
            "metrics": campaign_statistics(slow.directory, "honua", TESTS), "cold_start": self.baseline["cold_start"]}}}
        self.assertEqual(0, self.check(slow, baseline)[0])
        regressed = Campaign(self.root, "regressed", cpu="slow", slowdown={**everywhere, 50: 1.3 * 1.25})
        status, output = self.check(regressed, baseline)
        self.assertEqual(1, status)
        self.assertIn("REGRESSION honua/concurrent{concurrency:50} http_req_duration.med", output)
        # Another machine cannot use the allowance of the slow one, and an unknown one gets the common median.
        for cpu in ("fast", None):
            with self.subTest(cpu=cpu):
                status, output = self.check(Campaign(self.root, f"on-{cpu}", cpu=cpu, slowdown=everywhere), baseline)
                self.assertEqual(1, status)
                self.assertIn("::warning::Too few baseline campaigns", output)

    def test_an_error_over_the_budget_in_a_cpu_median_makes_the_baseline_unusable(self):
        broken = copy.deepcopy(self.baseline)
        broken["metrics"]["concurrent{concurrency:50}"]["errors.rate"] = None
        self.assertFalse(GATE["usable_baseline"]({**self.baseline, "by_cpu_model": {"slow": broken}}))

    def test_failed_requests_over_the_budget_and_an_invalid_baseline_still_fail(self):
        status, output = self.check(Campaign(self.root, "errors", failed=11))
        self.assertEqual(1, status)
        self.assertIn("INVALID honua-concurrent-run1.json", output)
        status, output = self.check(Campaign(self.root), {**self.baseline, "valid": False})
        self.assertEqual(1, status)
        self.assertIn("stored baseline is invalid", output)


class RecorderTests(TemporaryDirectoryCase):
    def record(self, campaigns):
        return RECORDER["record_baseline"]([(str(number), campaign.directory) for number, campaign in enumerate(campaigns, 1)], "tag")

    def test_the_baseline_is_the_median_campaign_and_keeps_each_one(self):
        factors = (1.0, 1.3, 1.1, 0.9, 1.05)
        campaigns = [Campaign(self.root, f"c{factor}", slowdown={50: factor}, cold=(1000 * factor, 33)) for factor in factors]
        baseline = self.record(campaigns)
        self.assertAlmostEqual(230 * 1.05, baseline["metrics"]["concurrent{concurrency:50}"]["http_req_duration.med"])
        self.assertEqual(1050, baseline["cold_start"]["cold_start_healthy.median_ms"])
        self.assertEqual(["1", "2", "3", "4", "5"], [campaign["workflow_run"] for campaign in baseline["campaigns"]])
        self.assertTrue(GATE["usable_baseline"](baseline))

    def test_a_cpu_model_needs_three_campaigns_for_its_own_median(self):
        cpus = ("slow", "slow", "slow", "fast", "fast")
        baseline = self.record([Campaign(self.root, f"c{number}", cpu=cpu, slowdown={50: 1.3 if cpu == "slow" else 1})
                                for number, cpu in enumerate(cpus)])
        self.assertEqual(["slow"], list(baseline["by_cpu_model"]))
        self.assertAlmostEqual(299, baseline["by_cpu_model"]["slow"]["metrics"]["concurrent{concurrency:50}"]["http_req_duration.med"])

    def test_a_baseline_needs_five_equal_clean_and_valid_campaigns(self):
        good = [Campaign(self.root, f"good{number}") for number in range(5)]
        with self.assertRaisesRegex(ValueError, "at least 5"):
            self.record(good[:3])
        with self.assertRaisesRegex(ValueError, "odd number"):
            self.record([*good, Campaign(self.root, "sixth")])
        with self.assertRaisesRegex(ValueError, "listed twice"):
            RECORDER["record_baseline"]([("1", campaign.directory) for campaign in good], "tag")
        metadata = json.loads((good[4].directory / "benchmark-metadata.json").read_text())
        good[4].write("benchmark-metadata.json", {**metadata, "runs": 5})
        with self.assertRaisesRegex(ValueError, "run 5: not a default regression campaign"):
            self.record(good)
        for options, message in (({"image": "other@sha256:2"}, "differ in image"), ({"commit": "b" * 40}, "differ in harness_commit"),
                                 ({"cpu": None}, "run 5: no CPU model recorded"),
                                 ({"dirty": True}, "run 5: the harness had uncommitted changes"),
                                 ({"failed": 11}, "run 5: INVALID honua-concurrent-run1.json")):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                self.record([*good[:4], Campaign(self.root, f"bad{message[-4:]}", **options)])

    def test_the_command_leaves_the_old_baseline_when_it_refuses(self):
        output = self.root / "baseline.json"
        output.write_text("original")
        arguments = ["record-baseline.py", "--release-tag", "tag", "--output", str(output),
                     "--campaign", f"1={Campaign(self.root).directory}"]
        with patch.object(sys, "argv", arguments), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(1, RECORDER["main"]())
        self.assertEqual("original", output.read_text())


class MeasuredSpreadTests(unittest.TestCase):
    def test_repetitions_on_one_host_pass_per_level_although_their_mixed_medians_differ(self):
        campaigns = json.loads(IDENTICAL_IMAGE_RUNS.read_text())
        mixed_failures, level_failures = 0, []
        for repetitions in campaigns.values():
            mixed = [run["mixed_median"] for run in repetitions]
            mixed_failures += max(mixed) > statistics.median(mixed) * (1 + THRESHOLD)
            usual = median_statistics([run["levels"] for run in repetitions])
            for run in repetitions:
                for level, values in run["levels"].items():
                    with contextlib.redirect_stdout(io.StringIO()):
                        level_failures += GATE["compare_row"](level, values, usual[level], THRESHOLD)
        self.assertGreater(mixed_failures, 0)
        self.assertEqual([], level_failures)

    def test_the_tracked_campaigns_pass_except_on_a_disturbed_host(self):
        baseline = json.loads(BASELINE.read_text())
        failed = []
        for campaign in baseline["campaigns"]:
            medians, _ = GATE["matching_baseline"](baseline, campaign["cpu_model"])
            with contextlib.redirect_stdout(io.StringIO()):
                if any([GATE["compare_row"](row, values, medians["metrics"][row], THRESHOLD)
                        for row, values in campaign["metrics"].items()]):
                    failed.append(campaign["workflow_run"])
        self.assertEqual(DISTURBED_BASELINE_CAMPAIGNS, failed)

    def test_the_tracked_baseline_holds_the_medians_of_its_campaigns(self):
        baseline = json.loads(BASELINE.read_text())
        self.assertTrue(GATE["usable_baseline"](baseline))
        self.assertEqual(campaign_medians(baseline["campaigns"]), {key: baseline[key] for key in ("metrics", "cold_start")})
        self.assertEqual(cpu_medians(baseline["campaigns"]), baseline["by_cpu_model"])


if __name__ == "__main__":
    unittest.main()
