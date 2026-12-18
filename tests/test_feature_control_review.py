"""Generator-control replay must neither select nor replace a failed calibration."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import feature_control_review as control
from feature_control_review import ISOLATED, OFF, ON


def rows(p95):
    return [{"throughput": 100, "p95": value} for value in p95]


class ControlReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "attempt"
        self.path.mkdir()

    def test_uses_ratios_of_medians_and_exact_original_tolerance(self):
        groups = {OFF: rows([300, 105, 100]), ON: rows([104] * 3), ISOLATED: rows([100] * 3)}
        self.assertFalse(control._statistics(groups)["failures"])
        groups[OFF][1]["p95"] += .001
        stats = control._statistics(groups)
        self.assertEqual(["local setup unsuitable: observer_off p95 varies by more than 5%"], stats["failures"])
        self.assertAlmostEqual(5.001, stats["deltas_pct"]["observer_off_vs_isolated"]["p95"])
        del groups[ISOLATED]
        groups[ON][0]["throughput"] = groups[ON][1]["throughput"] = 90
        stats = control._statistics(groups)
        self.assertEqual(["observer overhead exceeds 5%: throughput"], stats["failures"])
        self.assertEqual({"observer_on_vs_off"}, set(stats["deltas_pct"]))

    def test_raw_replay_checks_both_phases_and_rejects_reuse(self):
        hashes = {}
        plan = {"corpus_key": "v2", "corpus": {"mixed": ["parcel"]}, "warmup": 180, "measurement": 120}
        attempt = {"repetition": 1, "id": "attempt", "artifact_sha256": hashes}
        row = {"repetition": 1, "measurement_seconds": 120}
        for phase in ("warmup", "measurement"):
            prefix = "attempt/mixed:vus:10-isolated-" + phase
            config = {"scenario": "mixed", "phase": phase, "duration": plan[phase], "vus": 10,
                      "validation_sample_rate": 100, "rate": None}
            tags = {"valid": "true", "phase": phase, "request": "parcel"}
            points = "\n".join(json.dumps({"type": "Point", "metric": "feature_" + name,
                                          "data": {"value": value, "tags": tags}})
                               for name, value in (("started", 1), ("completed", 1), ("invalid", 0), ("latency", 123)))
            for suffix, content in (("-input.json", json.dumps(config)), ("-preflight.json", "[]"), (".jsonl", points)):
                path = self.directory / (prefix + suffix)
                path.write_text(content)
                hashes[prefix + suffix] = control.paired.digest(path)
            raw = control.evidence.summarize(path, plan[phase], phase)
            if phase == "warmup":
                row["warmup"] = raw
            else:
                row.update(counts=raw["counts"], throughput=1 / 120, p95=123, sha256=hashes[prefix + ".jsonl"],
                           raw_points=str(path))
        args = self.directory, plan, attempt, ({}, []), ISOLATED, row
        used = set()
        control._sample(*args, used)
        with self.assertRaisesRegex(ValueError, "Reused"):
            control._sample(*args, used)
        row["p95"] = 124
        with self.assertRaisesRegex(ValueError, "raw stream"):
            control._sample(*args, set())
        row["warmup"] = {}
        with self.assertRaisesRegex(ValueError, "warmup mismatch"):
            control._sample(*args, set())

    def test_terminal_needs_the_exact_rejection_and_no_timing_attempts(self):
        status = {"step": "isolated-honua", "status": "failed",
                  "reason": "ValueError: run-isolated-generator.py exited 1, see runner.log and retained reports"}
        errors = ["local setup unsuitable: observer_off p95 varies by more than 5%"]
        log = self.directory / "runner.log"
        log.write_text(f"calibration-honua.json, but failed gates: {errors}")
        (self.directory / "attempts.json").write_text("[]")
        args = self.directory, status, "isolated-honua"
        control._terminal(*args, errors)
        with self.assertRaisesRegex(ValueError, "Missing terminal"):
            control._terminal(*args, ["other issue"])
        (self.directory / "pair1-honua").mkdir()
        with self.assertRaisesRegex(ValueError, "measurements"):
            control._terminal(*args, errors)

    def test_pooled_evidence_never_replaces_a_rejection_or_imputes_geo_controls(self):
        def attempt(name, isolated, passed, hour):
            groups = {OFF: rows([106] * 3), ON: rows([104] * 3)}
            geo = control._statistics(groups)
            groups[ISOLATED] = rows([isolated] * 3)
            result = {"campaign": name, "passed": passed, "step": "complete" if passed else "isolated-honua",
                      "servers": {"honua": control._statistics(groups),
                                  "geoserver": control._statistics(groups) if passed else geo}}
            return result, {"host": 1}, {"boot_id": "generator"}, {
                "runner_sha256": "abc", "utc": f"2026-12-15T0{hour}:00:00+00:00"}
        first = attempt("r7", 100, False, 1)
        second = attempt("r8", 111, False, 2)
        # Both trials fail independently but the pooled sensitivity lies inside the gate.
        with patch.object(control, "_attempt", side_effect=[first, second]):
            review = control.review("r7", "r8")
        self.assertFalse(review["repeat"]["passed"])
        self.assertFalse(review["pooled_sensitivity"]["honua"]["failures"])
        self.assertEqual(6, len(review["pooled_sensitivity"]["honua"]["samples"][OFF]))
        second = attempt("r8", 105, True, 2)
        with patch.object(control, "_attempt", side_effect=[first, second]):
            review = control.review("r7", "r8")
        self.assertTrue(review["repeat"]["passed"])
        self.assertNotIn(ISOLATED, review["pooled_sensitivity"]["geoserver"]["samples"])
        second[1]["host"] = 2
        with patch.object(control, "_attempt", side_effect=[first, second]), self.assertRaisesRegex(ValueError, "unchanged"):
            control.review("r7", "r8")
        with patch.object(control, "_attempt", side_effect=[first, first]), self.assertRaisesRegex(ValueError, "unchanged"):
            control.review("r7", "r7")
