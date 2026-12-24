import os
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
LAUNCHER = runpy.run_path(str(SCRIPTS / "run-standard-campaign.py"))
CALIBRATION = runpy.run_path(str(SCRIPTS / "compare-benchmark-calibration.py"))


class StandardCampaignTests(unittest.TestCase):
    @patch.dict(os.environ, {"GEOBENCH_CORPUS": "v2", "GEOBENCH_GENERATOR_HOST": "load", "GEOBENCH_SUT_HOST": "sut"})
    def test_standard_maps_always_use_the_points_corpus(self):
        tracks = ["geoservices-export", "wms-filtered"]
        for phase in ("smoke", "calibration", "benchmark"):
            with self.subTest(phase=phase), patch("subprocess.run") as run, patch("builtins.print"):
                self.assertEqual(LAUNCHER["main"](["--phase", phase, "--campaign", "corpus", "--tracks", *tracks]), 0)
                calls = [c for c in run.call_args_list if c.args[0][0] == "bash"]
                self.assertTrue(calls)
                for call in calls:
                    self.assertEqual(call.kwargs["env"]["GEOBENCH_CORPUS"], "v1")

    def test_direct_standard_runner_rejects_complex_corpus_before_setup(self):
        # The incomplete host pair also prevents setup if the corpus guard regresses.
        env = dict(PATH=os.environ["PATH"], GEOBENCH_CORPUS="v2", GEOBENCH_GENERATOR_HOST="load")
        result = subprocess.run(["bash", SCRIPTS / "run-benchmark.sh"], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("GEOBENCH_CORPUS", result.stderr)

    def test_merge_tracks_alternate_starting_server(self):
        tracks = ["attribute-filter", "spatial-bbox", "concurrent", "wfs-getfeature"]
        runs = list(LAUNCHER["plan"]("benchmark", "test", tracks))
        self.assertEqual(len(runs), 5)
        self.assertEqual(len({run["env"]["RESULT_TIMESTAMP"] for run in runs}), 5)
        for i, run in enumerate(runs):
            env = run["env"]
            self.assertEqual(env["TESTS"], " ".join(tracks))
            self.assertEqual(env["SERVERS"], "honua geoserver" if i % 2 == 0 else "geoserver honua")
            self.assertEqual(env["GEOBENCH_GENERATOR_CPUS"], "8")
            self.assertEqual(env["WFS_GETFEATURE_SCENARIOS"], "base,small,medium,large")
            self.assertEqual(env["CONCURRENT_LEVELS"], "1,10,50,100")
            self.assertNotIn("GEOBENCH_GENERATOR_HOST", env)
            self.assertEqual(env["RUNS"], "1")

    def test_combined_maps_and_tiles_use_native_delivery_throughout(self):
        tracks = ["wms-getmap", "wms-reprojection", "wms-getfeatureinfo", "wms-filtered", "wmts", "mvt-tiles"]
        for phase, size in (("smoke", 1), ("calibration", 6), ("benchmark", 5)):
            runs = list(LAUNCHER["plan"](phase, "test", tracks))
            self.assertEqual(len(runs), size)
            for run in runs:
                env = run["env"]
                self.assertEqual(env["WMTS_CACHE_TIER"], "native_tile_delivery")
                self.assertEqual(env["WMTS_CACHE_POLICY"], "warm")
                self.assertEqual(env["CACHE_TIER_DEFAULT"], "baseline")
                self.assertIn("wmts", env["TESTS"].split())
                self.assertIn("mvt-tiles", env["TESTS"].split())

    def test_calibration_pairing_and_workload_selection(self):
        tracks = ["attribute-filter", "concurrent", "wfs-getfeature"]
        runs = list(LAUNCHER["plan"]("calibration", "test", tracks))
        self.assertEqual([run["env"]["GEOBENCH_GENERATOR_CPUS"] for run in runs], list("488448"))
        for i, run in enumerate(runs):
            env = run["env"]
            self.assertEqual(env["TESTS"], "concurrent wfs-getfeature")
            self.assertEqual(env["CONCURRENT_LEVELS"], "100")
            self.assertEqual(env["WFS_GETFEATURE_SCENARIOS"], "small")
            self.assertEqual(env["SERVERS"], "geoserver honua" if i // 2 == 1 else "honua geoserver")

    def test_smoke_uses_short_durations_no_calibration(self):
        [run] = LAUNCHER["plan"]("smoke", "test", ["geoservices-query", "geoservices-identify"])
        env = run["env"]
        self.assertEqual(env["GEOSERVER_GSR_ENABLED"], "1")
        self.assertEqual(env["GEOSERVICES_QUERY_DURATION"], "5s")
        self.assertEqual(env["GEOSERVICES_IDENTIFY_WARMUP"], "3s")

    def test_reject_unsafe_labels_duplicate_and_unknown_tracks(self):
        for name, tracks in (("../test", ["wmts"]), ("test", ["wmts", "wmts"]), ("test", ["unknown"])):
            with self.subTest(name=name, tracks=tracks), self.assertRaises(ValueError):
                list(LAUNCHER["plan"]("benchmark", name, tracks))

    def test_tolerance_on_both_medians(self):
        for rps, p95, eligible in [(105, 95, True), (94, 100, False), (99, 106, False)]:
            samples = {("wmts", "z0", "honua"): {
                "four": [{"rps": 100, "p95": 100}] * 2 + [{"rps": 400, "p95": 40}],
                "eight": [{"rps": rps, "p95": p95}] * 2 + [{"rps": 40, "p95": 400}],
            }}
            result = CALIBRATION["compare_rows"](samples)
            self.assertEqual(result["eligible"], eligible)
            self.assertEqual(result["rows"][0]["eligible"], eligible)
            self.assertEqual(bool(result["issues"]), not eligible)
