import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "scripts/run-raster-campaign.py"
sys.path.insert(0, str(script.parent))
spec = importlib.util.spec_from_file_location("raster_campaign", script)
campaign = importlib.util.module_from_spec(spec)
spec.loader.exec_module(campaign)


class RasterCampaignTests(unittest.TestCase):
    def run_campaign(self, root, *args):
        stdout = io.StringIO()
        with patch.object(campaign, "ROOT", root), patch.object(sys, "argv", ["run", "--campaign", "raster", *args]), \
                patch.dict(os.environ, {"GEOBENCH_RASTER_PATH": "", "POSTGIS_LOG_MIN_DURATION_STATEMENT": "",
                                        "GEOBENCH_RASTER_GENERATOR_HOST": "", "GEOBENCH_RASTER_SUT_HOST": "",
                                        "GEOBENCH_RASTER_GENERATOR_CPUS": "", "K6_IMAGE": ""}), redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = campaign.main()
        return code, stdout.getvalue()

    def test_counterbalanced_plan_does_not_touch_disk(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _, output = self.run_campaign(root, "--plan", "--repetitions", "2")
            manifest = json.loads(output)
            self.assertEqual(manifest["scenarios"], {"wcs": ["small", "medium", "large", "native256"],
                                                    "cog-export": ["medium", "hd512", "native256"]})
            _, subset = self.run_campaign(root, "--plan", "--wcs", "large", "--export", "native256")
            self.assertEqual(json.loads(subset)["scenarios"], {"wcs": ["large"], "cog-export": ["native256"]})
            self.assertNotIn("generator", manifest)
            self.assertEqual(manifest["window_mode"], "moving")
            self.assertEqual(manifest["timeout_seconds"], 60)
            self.assertIs(manifest["separate_drain"], True)
            pairs = manifest["pairs"]
            self.assertEqual([(p["pair"], p["vus"], p["servers"][0]) for p in pairs],
                             [(1, 1, "honua"), (1, 4, "geoserver"), (2, 4, "honua"), (2, 1, "geoserver")])
            self.assertEqual(list(root.iterdir()), [])

    def test_explicit_timeout_and_failure_preserved_after_following_pair(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "scripts").mkdir()
            harness = root / "scripts/run-benchmark.sh"
            harness.write_text('#!/bin/sh\nprintenv RASTER_TIMEOUT_SECONDS\nif [ "$WCS_VUS" = 1 ]; then exit 3; fi\n')
            harness.chmod(0o755)
            for invalid in ("0", "61", "0.5"):
                with self.assertRaises(SystemExit):
                    self.run_campaign(root, "--plan", "--timeout", invalid)
            code, _ = self.run_campaign(root, "--repetitions", "1", "--keep-going", "--timeout", "10")
            self.assertEqual(code, 3)
            results = root / "results"
            self.assertEqual(json.loads((results / "raster-manifest.json").read_text())["timeout_seconds"], 10)
            self.assertEqual((results / "raster-r1-vu4/orchestrator.log").read_text(), "10\n")

    def test_isolated_plan_and_harness_receive_same_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(SystemExit):
                self.run_campaign(root, "--plan", "--generator-host", "bench-load")
            with self.assertRaises(SystemExit):
                self.run_campaign(root, "--plan", "--generator-cpus", "8")
            args = ["--generator-host", "bench-load", "--sut-host", "bench-sut.internal", "--only", "r1-vu4"]
            _, output = self.run_campaign(root, *args, "--plan")
            self.assertEqual(json.loads(output)["generator"], {
                "mode": "ssh", "generator_host": "bench-load", "sut_host": "bench-sut.internal",
                "k6_image": campaign.K6_IMAGE, "cpus": 4, "memory_bytes": 4 * 1024**3,
            })
            self.assertEqual(list(root.iterdir()), [])
            (root / "scripts").mkdir()
            harness = root / "scripts/run-benchmark.sh"
            harness.write_text("#!/bin/sh\nprintenv GEOBENCH_RASTER_GENERATOR_HOST GEOBENCH_RASTER_SUT_HOST GEOBENCH_RASTER_GENERATOR_CPUS K6_IMAGE\n")
            harness.chmod(0o755)
            code, _ = self.run_campaign(root, *args, "--generator-cpus", "8")
            self.assertEqual(code, 0)
            log = root / "results/raster-r1-vu4/orchestrator.log"
            self.assertEqual(log.read_text().splitlines(), ["bench-load", "bench-sut.internal", "8", campaign.K6_IMAGE])
            with self.assertRaises(SystemExit):
                self.run_campaign(root, *args, "--generator-cpus", "4")

    def test_single_pair_sets_runtime_contract_and_preserves_existing_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "scripts").mkdir()
            harness = root / "scripts/run-benchmark.sh"
            harness.write_text('#!/bin/sh\nprintenv RESULT_TIMESTAMP COMPOSE_PROJECT_NAME SERVERS WCS_VUS COG_EXPORT_FORMAT POSTGIS_LOG_MIN_DURATION_STATEMENT RASTER_WINDOW_MODE\n')
            harness.chmod(0o755)
            args = ["--repetitions", "2", "--only", "r2-vu1", "--window-mode", "aligned"]
            code, _ = self.run_campaign(root, *args)
            self.assertEqual(code, 0)
            results = root / "results"
            manifest = json.loads((results / "raster-manifest.json").read_text())
            self.assertEqual(len(manifest["pairs"]), 4)
            self.assertEqual(manifest["window_mode"], "aligned")
            log = results / "raster-r2-vu1/orchestrator.log"
            before = log.read_text()
            self.assertEqual(before.splitlines(), ["raster-r2-vu1", "gb-raster-r2-vu1", "geoserver honua", "1", "geotiff", "-1", "aligned"])
            self.assertEqual(manifest["postgis_log_min_duration_statement"], "-1")
            with self.assertRaises(SystemExit):
                self.run_campaign(root, *args)
            self.assertEqual(log.read_text(), before)
