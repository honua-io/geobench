"""Point suite settings must reach the workload, Compose and independent replay."""

import json
import runpy
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import benchmark_remote_k6
import point_query_evidence as points


class PointQueryTests(unittest.TestCase):
    def test_predeclared_settings_reach_k6(self):
        plan = runpy.run_path(str(SCRIPTS / "run-standard-campaign.py"))["plan"]
        jobs = list(plan("benchmark", "check", ["wfs-getfeature", "pagination", "concurrent"]))
        script = (SCRIPTS / "run-benchmark.sh").read_text()
        function = script[script.index("build_k6_env_flags() {"):]
        function = function[:function.index("\n}") + 2]
        for track in ("wfs-getfeature", "pagination", "concurrent"):
            env = jobs[0]["env"]
            args = subprocess.check_output(["bash", "-c", function + '\nbuild_k6_env_flags "$1"', "_", track],
                                           env=env, text=True).splitlines()
            actual = benchmark_remote_k6.workload_env(args)
            receipt = {"point_query_env": points.generator_env(track, {**actual, "HONUA_API_KEY": "secret"})}
            self.assertNotIn("secret", json.dumps(receipt))
            points.verify_generator(track, receipt)
            for name, value in points.query_env(track).items():
                self.assertEqual(actual[name], value)
            for name in points.POLICIES.keys() - points.query_env(track).keys():
                self.assertNotIn(name, actual)
            # QGIS responses need not hold an exact total, so k6 does not require one.
            qgis = subprocess.check_output(["bash", "-c", "server=qgis\n" + function + '\nbuild_k6_env_flags "$1"', "_", track],
                                           env=env, text=True)
            self.assertFalse([name for name in points.POLICIES if name in qgis])

    def test_runner_defaults_to_exact_counts_and_refuses_unknown_policies(self):
        script = (SCRIPTS / "run-benchmark.sh").read_text()
        block = script[script.index("export HONUA_NUMBER_MATCHED_POLICY="):]
        block = block[:block.index("\nesac") + 5] + '\necho "$HONUA_NUMBER_MATCHED_POLICY $HONUA_WFS_NUMBER_MATCHED_POLICY"'
        for env, code, output in (({}, 0, "Exact Exact"), ({"HONUA_NUMBER_MATCHED_POLICY": "OmitWhenExpensive"}, 0, "OmitWhenExpensive Exact"),
                                  ({"HONUA_WFS_NUMBER_MATCHED_POLICY": "Never"}, 2, "")):
            result = subprocess.run(["bash", "-c", block], env=env, capture_output=True, text=True)
            self.assertEqual((code, output), (result.returncode, result.stdout.strip()))
            self.assertEqual("OmitWhenExpensive" in output, "diagnostic configuration omitted_totals" in result.stderr)

    def test_receipts_prove_the_timed_validators_received_their_settings(self):
        for track in ("wfs-getfeature", "wfs-filtered", "pagination", "spatial-bbox", "attribute-filter", "concurrent"):
            controls = points.query_env(track)
            with self.assertRaisesRegex(ValueError, "generator"):
                points.verify_generator(track, {})
            for key in controls:
                missing = {k: v for k, v in controls.items() if k != key}
                for env in (missing, {**controls, key: "drift"}):
                    receipt = {"point_query_env": points.generator_env(track, env)}
                    with self.assertRaisesRegex(ValueError, "generator"):
                        points.verify_generator(track, receipt)
        points.verify_generator("wms-getmap", {})

    def test_replay_requires_runtime_policy_and_unchanged_request_settings(self):
        env = ["ApiKey=unrelated", "OGCFEATURES__NUMBERMATCHEDPOLICY=Exact", "Wfs20__NumberMatchedPolicy=Exact"]
        runtime = {"count_policies": points.count_policies(env)}
        self.assertNotIn("ApiKey", json.dumps(runtime))
        for track in ("wfs-getfeature", "wfs-filtered", "pagination", "spatial-bbox", "attribute-filter", "concurrent"):
            controls = points.query_env(track)
            tests = {track: {"point_query_env": controls}}
            points.verify(tests, runtime)
            with self.assertRaisesRegex(ValueError, "exact counts"):
                points.verify(tests, {})
            for key in controls:
                with self.subTest(track=track, key=key), self.assertRaisesRegex(ValueError, "pinned"):
                    points.verify({track: {"point_query_env": {**controls, key: "drift"}}}, runtime)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            points.count_policies([*env, "wfs20:NumberMatchedPolicy=UnknownWhenExpensive"])
        self.assertEqual(points.query_env("wms-getmap"), {})
