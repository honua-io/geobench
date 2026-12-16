import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import paired_features as paired


class GeoServicesGateTests(unittest.TestCase):
    def check_gate(self, protocol, corpus, failure=None):
        steps, calls = [], []
        job = {"protocol": protocol, "corpus": corpus, "scenarios": ["mixed:vus:10", "page"]}
        plan = {"protocol": protocol, "corpus_key": corpus, "servers": paired.SERVERS,
                "images": {"k6": {}}, "dataset_sha256": "pinned", "effective_compose": {},
                "honua_profile": "automatic-bounded", "isolated_generator": {}, "generator_budget": {},
                "compression": "identity", "harness": {}, "corpus": {"requests": [{"id": "page"}]}}

        def run(directory, name, *args):
            if name == "run-observer-calibration.py":
                raise RuntimeError("controls reached")
            self.assertEqual(name, paired.FEATURE)
            output = args[args.index("--output") + 1]
            if "--prepare-only" in args:
                output.mkdir(exist_ok=True)
                paired.write(output / "campaign.json", plan)
            if "--smoke" not in args:
                return
            calls.append(args)
            self.assertEqual(output, directory / "gsr-smoke")
            self.assertEqual(args[args.index("--mode") + 1], "diagnostic")
            self.assertEqual("--capture-gsr-page" in args, corpus == "v2")
            self.assertNotIn("--v2-diagnostic-subset", args)
            self.assertNotIn("--limit", args)
            if "--resume" in args:
                if failure:
                    raise ValueError(failure)
                attempts = [{"server": s, "id": "pair1-" + s, "repetition": 1, "status": "passed"}
                            for s in paired.SERVERS]
                geo = output / "pair1-geoserver"
                geo.mkdir()
                versions = dict.fromkeys(["gs-main", "gs-ogcapi-features", "gs-gsr"], "3.0.3-SNAPSHOT")
                paired.write(geo / "plugins.json", {"versions": versions})
                paired.write(output / "report.json", {"valid": True, "attempts": attempts})

        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            for name in ["adapters/honua/init-raster.sh", "data/small/init.sql", "data/complex/init.sql"]:
                path = Path(name)
                path.parent.mkdir(parents=True)
                path.touch()
                path.chmod(0o755)
            with (patch.object(paired.subprocess, "check_output", return_value=str(Path.cwd())),
                  patch.object(paired, "remote_config", return_value={}), patch.object(paired, "verify_plan"),
                  patch.object(paired, "probe", return_value={}), patch.object(paired, "run", run),
                  self.assertRaisesRegex(ValueError if failure else RuntimeError, failure or "controls reached")):
                paired.campaign(Path.cwd(), steps.append, job, "revision")
        self.assertEqual(len(calls), 2 if protocol == "gsr" else 0)
        self.assertEqual(steps[-1], "gsr-smoke" if failure else "observer")

    def test_record_count_and_oversized_capture_fail_before_any_controls(self):
        self.check_gate("gsr", "v1", "semantic preflight/load failed")
        self.check_gate("gsr", "v2", "GSR page retained for offline validation before k6")

    def test_eligible_page_and_other_protocols_reach_controls(self):
        self.check_gate("gsr", "v2")
        self.check_gate("ogc", "v1")
        self.check_gate("wms", "raster")
