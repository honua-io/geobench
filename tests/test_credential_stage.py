"""Regression checks for the offline instrumented credential diagnostic."""
import importlib.util
import sys
import unittest
from pathlib import Path

STAGES = Path(__file__).parents[1] / "scripts/honua-performance/follow-up/ogc-bbox-stages"
sys.path.insert(0, str(STAGES))
import analyze

spec = importlib.util.spec_from_file_location("medium_plan", STAGES / "credential/medium-plan.py")
medium_plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(medium_plan)


class CredentialStageTests(unittest.TestCase):
    def test_plan_uses_bound_spatial_predicates(self):
        q = "Query Text: SELECT COUNT(*) FROM public.bench_points WHERE geom && $1\n"
        self.assertEqual(medium_plan.decision(q)["plan_binding"], "undetermined")
        self.assertEqual(medium_plan.decision(q + " Index Cond: (geom && $1)")["plan_binding"], "generic")
        custom = " Filter: st_intersects(geom, '" + "0A" * 45 + "'::geometry)"
        self.assertEqual(medium_plan.decision(q + custom)["plan_binding"], "custom")
        self.assertEqual(medium_plan.decision(q + custom + "\n Index Cond: (geom && $1)")["plan_binding"], "undetermined")

    def test_multiclient_marks_share_one_measured_provider_call(self):
        points = [analyze.BOUNDARIES[0][1], *(end for _, _, end in analyze.BOUNDARIES)]
        index = points.index("connection.resolved")
        points[index:index] = ["decrypt.begin", *[end for _, _, end in analyze.credential_stages("candidate")]]
        index = points.index("source.end")
        points[index:index] = ["count.begin", "count.end"]
        ticks = {name: i * 100 for i, name in enumerate(points)}
        rows = [{"client": i, "seq": 0, "id": str(i), "duration": 25, "bytes": 8000, "status": 200, "ticks": dict(ticks)} for i in range(2)]
        block = {"mode": "candidate", "shape": "equality", "round": 1, "startUtc": "a", "endUtc": "b", "frequency": 1_000_000,
                     "perClient": 1, "clients": 2, "elapsed": 30, "samples": rows}
        self.assertEqual(analyze.summarize(block)["provider_calls"], 1)
        block.update(clients=1, perClient=2)
        with self.assertRaisesRegex(ValueError, "sharing"):
            analyze.summarize(block)
        block.update(clients=2, perClient=1)
        rows[1]["ticks"]["batch.enrolled"] = ticks["batch.dispatch"] + 1
        with self.assertRaisesRegex(ValueError, "negative authorization_queue"):
            analyze.summarize(block)
