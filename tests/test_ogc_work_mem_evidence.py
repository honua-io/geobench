"""Replay OGC v2 work_mem evidence in both controls and measured windows."""
import unittest
from unittest.mock import patch

import test_feature_balanced as controls
import test_feature_windows as windows

import feature_control_review as review
import feature_evidence as evidence
import paired_features as paired
from feature_contract import fingerprint


class WorkMemEvidenceTests(unittest.TestCase):
    def fixture(self, case):
        fixture = case()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.directory, self.plan = fixture.directory, fixture.plan
        self.profile(tuned=True)
        return fixture

    def profile(self, *, tuned):
        command = ["postgres", "-c", "max_connections=200"]
        if tuned:
            self.plan["calibration_design"] = evidence.BALANCED_DESIGN
            self.plan["v2_ogc_work_mem_mib"] = 16
            command.extend(["-c", "work_mem=16MB"])
        else:
            self.plan.pop("v2_ogc_work_mem_mib")
        self.plan["effective_compose"] = {
            server: {"services": {f"postgis-{server}": {"command": command}}} for server in paired.SERVERS
        }

    def record(self, attempt, setting):
        folder = self.directory / attempt["id"]
        database = paired.read(folder / "database.json")
        database["settings"] = {"work_mem": setting}
        paired.write(folder / "database.json", database)
        paired.write(folder / "compose.json", self.plan["effective_compose"][attempt["server"]])
        attempt["database_fingerprint"] = fingerprint(database)
        attempt["artifact_sha256"] = {str(path.relative_to(self.directory)): paired.digest(path)
                                       for path in folder.iterdir()}

    def test_rejected_control_summary_discloses_the_profile(self):
        fixture = self.fixture(controls.RotatingControls)
        preflight = fixture.preflight

        def tuned_preflight(folder, attempt):
            config = preflight(folder, attempt)
            self.record(attempt, "16384")
            return config

        paired.write(self.directory / "campaign.json", self.plan)
        with patch.object(fixture, "preflight", side_effect=tuned_preflight):
            fixture.collect(geo_p95=105.001)
        with self.assertRaisesRegex(ValueError, "geoserver.*observer_off p95") as ctx:
            paired.verify_balanced(self.directory, self.plan, fixture.probe)
        paired.write(self.directory / "runner-status.json",
                     {"step": "verify-calibration", "status": "failed", "reason": f"ValueError: {ctx.exception}"})
        with patch("full_suite.feature_plan", return_value=self.plan):
            summary = review.review_attempt(self.directory)
        self.assertFalse(summary["passed"])
        self.assertEqual(summary["v2_ogc_work_mem_mib"], 16)

    def test_control_rejects_rehashed_default_setting_before_comparison(self):
        fixture = self.fixture(controls.RotatingControls)
        attempt = {"id": "observer-test-pair1-geoserver", "server": "geoserver", "cleaned": True}
        folder = self.directory / attempt["id"]
        folder.mkdir()
        fixture.preflight(folder, attempt)
        self.record(attempt, "16384")
        review._preflight(self.directory, self.plan, attempt)
        self.record(attempt, "4096")
        with self.assertRaisesRegex(ValueError, "work_mem"):
            review._preflight(self.directory, self.plan, attempt)

    @patch.object(evidence, "validate_source_trace", return_value={})
    def test_attempt_requires_own_receipts_and_matching_fingerprint_and_command(self, _trace):
        fixture = self.fixture(windows.RecordWindowTests)
        attempt = fixture.execute("honua", bad=["empty-warmup"])

        def failures():
            errors, _, _ = evidence._check_attempt(self.directory, self.plan, True, attempt)
            return " ".join(errors)

        self.record(attempt, "16384")
        self.assertFalse(failures())
        for name in ("database.json", "compose.json"):
            with self.subTest(name=name):
                hashes = attempt["artifact_sha256"]
                relative = f"{attempt['id']}/{name}"
                other = f"pair2-honua/{name}"
                path = self.directory / other
                path.parent.mkdir(exist_ok=True)
                path.write_bytes((self.directory / relative).read_bytes())
                hashes[other] = hashes.pop(relative)
                self.assertIn(f"attempt-local {name}", failures())
                hashes[relative] = hashes.pop(other)
        attempt["database_fingerprint"] = "stale"
        self.assertIn("fingerprint", failures())
        self.record(attempt, "16384")
        relative = f"{attempt['id']}/compose.json"
        path = self.directory / relative
        paired.write(path, {"services": {"postgis-honua": {"command": ["postgres"]}}})
        self.assertIn("modified evidence", failures())
        attempt["artifact_sha256"][relative] = paired.digest(path)
        self.assertIn("PostgreSQL command", failures())

    @patch.object(evidence, "validate_source_trace", return_value={})
    @patch.object(evidence, "calibration_failures", return_value=[])
    def test_report_discloses_only_opt_in_and_withholds_unmarked_tuning(self, _calibration, _trace):
        fixture = self.fixture(windows.RecordWindowTests)
        attempts = [fixture.execute(server, rep) for rep, order in enumerate(paired.ORDER, 1) for server in order]

        def report(setting):
            for attempt in attempts:
                self.record(attempt, setting)
            return evidence.report(self.directory, self.plan, attempts)

        tuned = report("16384")
        self.assertTrue(tuned["publishable"], tuned["failures"])
        self.assertEqual(paired.read(self.directory / "report.json")["v2_ogc_work_mem_mib"], 16)
        self.assertIn("`work_mem` of 16 MiB", (self.directory / "report.md").read_text())
        del self.plan["calibration_design"]
        with self.assertRaisesRegex(ValueError, "balanced calibration"):
            report("16384")
        self.profile(tuned=False)
        unmarked = report("16384")
        self.assertFalse(unmarked["accounted"])
        self.assertFalse(unmarked["paired_ratios"])
        self.assertIn("work_mem", " ".join(unmarked["failures"]))
        default = report("4096")
        self.assertTrue(default["publishable"], default["failures"])
        self.assertNotIn("v2_ogc_work_mem_mib", default)
        self.assertNotIn("work_mem", (self.directory / "report.md").read_text())
