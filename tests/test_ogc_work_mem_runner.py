import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import paired_features as paired
from full_suite_plan import feature_job

FLAG = "--v2-ogc-work-mem-mib"
REVISION = "a" * 40
SPEC = importlib.util.spec_from_file_location("memory_runner", ROOT / "scripts/run-feature-campaign.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class OgcWorkMemRunnerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.root = Path.cwd()
        for folder in ("src/tests", "scripts", "config", "data/small", "data/complex", "adapters/honua"):
            Path(folder).mkdir(parents=True)
        for key in ("v1", "v2"):
            corpus = Path(runner.CORPORA[key])
            corpus.write_bytes((ROOT / corpus).read_bytes())
        for name in ("data/small/init.sql", "data/complex/init.sql", "adapters/honua/init-raster.sh", "docker-compose.yml"):
            Path(name).touch()
            Path(name).chmod(0o755)
        images = {s: {"reference": s} for s in (*paired.SERVERS, "postgis", "k6")}
        images["honua"]["labels"] = {"org.opencontainers.image.revision": REVISION,
                                    "honua.runtime.compilation": "native-aot"}
        self.enterContext(patch.dict(os.environ, {s.upper() + "_IMAGE": s for s in images}))
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.images = self.enterContext(patch.object(runner, "resolve_images", return_value=images))
        self.enterContext(patch.object(runner, "host_identity", return_value={"logical_cpus": 8}))
        self.enterContext(patch.object(runner, "source_fingerprint", return_value="source"))
        services = {s: {"environment": {}, "healthcheck": {}, "volumes": []}
                    for s in (*paired.SERVERS, "postgis-honua", "postgis-geoserver", "k6")}
        self.enterContext(patch.object(runner, "command", return_value=json.dumps({"services": services})))

    def prepare(self, *args):
        with patch.object(sys, "argv", ["campaign", "--prepare-only", *map(str, args)]):
            self.assertEqual(runner.main(), 0)

    def test_only_16_mib_for_complex_ogc_is_accepted_before_image_inspection(self):
        for protocol, corpus, value in (("ogc", "v1", "16"), ("wms", "v2", "16"),
                                        ("gsr", "v2", "16"), ("ogc", "v2", "64")):
            with self.subTest(protocol=protocol, corpus=corpus, value=value), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                self.prepare("--protocol", protocol, "--corpus", corpus, FLAG, value)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.prepare("--mode", "comparison", "--corpus", "v2", FLAG, "16")
        self.images.assert_not_called()

    def test_tuned_comparison_cannot_resume_without_balanced_design(self):
        output = self.root / "results/comparison"
        args = ["--mode", "comparison", "--corpus", "v2", "--record-invalid-windows", FLAG, "16",
                "--generator-host", "generator", "--sut-host", "sut", "--output", output,
                "--scenarios", ",".join(feature_job("ogc", "v2")["scenarios"])]
        self.prepare(*args)
        self.prepare(*args, "--resume")
        path = output / "campaign.json"
        plan = paired.read(path)
        del plan["calibration_design"]
        path.write_text(json.dumps(plan))
        with self.assertRaisesRegex(ValueError, "balanced calibration"):
            self.prepare(*args, "--resume")

    def test_both_databases_match_live_compose_and_resume_requires_same_setting(self):
        output = self.root / "results/tuned"
        args = ["--corpus", "v2", "--output"]
        self.prepare(*args, "results/default")
        baseline = paired.read(Path("results/default/campaign.json"))
        self.assertNotIn("v2_ogc_work_mem_mib", baseline)
        self.prepare(*args, output, FLAG, "16")
        plan = paired.read(output / "campaign.json")
        self.assertEqual(plan["v2_ogc_work_mem_mib"], 16)
        self.assertNotEqual(plan["binding"], baseline["binding"])
        self.prepare(*args, output, FLAG, "16", "--resume")
        with self.assertRaisesRegex(ValueError, "Resume refused"):
            self.prepare(*args, output, "--resume")
        self.assertEqual(plan, paired.read(output / "campaign.json"))
        for server in paired.SERVERS:
            name = "postgis-" + server
            expected = baseline["effective_compose"][server]
            command = expected["services"][name]["command"]
            self.assertFalse(any("work_mem" in arg for arg in command))
            command.extend(["-c", "work_mem=16MB"])
            self.assertEqual(plan["effective_compose"][server], expected)
            attempt = {"id": "control-" + server, "server": server}
            with (patch.object(runner, "wait_ready", side_effect=ValueError("stop before startup")),
                  patch.object(runner, "record_resources", return_value={}), patch.object(runner, "cleanup")):
                runner.execute_attempt(output, plan, attempt, lambda: None)
            self.assertEqual(attempt["error"], "stop before startup")
            live = paired.read(output / attempt["id"] / "compose.json")
            self.assertEqual(live["services"][name]["command"], command)

    def test_paired_tuning_keeps_fresh_balanced_controls_and_binds_plan(self):
        self.check_paired_rotation("v2")

    def test_v1_rotation_is_bound_to_prepare_and_resume_without_recording_invalid_windows(self):
        self.check_paired_rotation("v1")

    def check_paired_rotation(self, corpus):
        output = self.root / "results/paired"
        remote = {"generator_host": "generator", "sut_host": "sut", "sut_bind_ip": "10.0.0.1"}
        job = feature_job("ogc", corpus)
        tuned = dict(job, v2_ogc_work_mem_mib=16) if corpus == "v2" else job
        self.assertEqual("--rotate-v1-controls" in job["argv"], corpus == "v1")
        self.assertNotIn("--rotate-v1-controls", feature_job("gsr", corpus)["argv"])
        steps = []

        def run(directory, name, *args):
            if name == "run-observer-calibration.py":
                self.assertEqual(args, ("--campaign", directory, "--scenarios", "mixed:vus:10"))
                return
            self.assertEqual(name, paired.FEATURE)
            if corpus == "v2":
                self.assertEqual(args[args.index(FLAG) + 1], "16")
                self.assertIn("--record-invalid-windows", args)
                self.assertNotIn("--rotate-v1-controls", args)
            else:
                self.assertIn("--rotate-v1-controls", args)
                self.assertNotIn(FLAG, args)
                self.assertNotIn("--record-invalid-windows", args)
            if "--prepare-only" in args:
                self.prepare(*args)
                return
            self.assertIn("--resume", args)
            self.assertIn("--calibration", args)
            raise RuntimeError("comparison reached")

        with (patch.object(paired.subprocess, "check_output", return_value=str(self.root)),
              patch.object(paired, "remote_config", return_value=remote), patch.object(paired, "run", run),
              patch.object(paired, "probe", return_value={}), patch.object(paired, "verify_balanced", return_value={}),
              patch.object(runner, "kms_binding", return_value={"region": "test"}),
              patch("feature_managed_kms.kms_binding", return_value={"region": "test"}),
              self.assertRaisesRegex(RuntimeError, "comparison reached")):
            paired.campaign(output, steps.append, tuned, REVISION)
        self.assertEqual(steps, ["prepare", "observer", "verify-calibration", "comparison"])
        plan = paired.read(output / "campaign.json")
        if corpus == "v1":
            self.assertNotIn("mixed_validation_design", plan)
            self.assertTrue(paired.require_design(plan))
            self.assertNotIn("record_invalid_windows", plan)
            self.assertTrue((output / "generator-probe-after.json").is_file())
            return
        self.assertEqual(plan.pop("mixed_validation_design"), "paired-slot-rotation-v1")
        self.assertTrue(paired.require_design(plan))  # Legacy receipt replay.
        with patch("feature_managed_kms.kms_binding", return_value={"region": "test"}), \
                self.assertRaisesRegex(ValueError, "mixed validation"):
            paired.verify_plan(plan, remote, tuned, REVISION)
        with patch("feature_managed_kms.kms_binding", return_value={"region": "test"}), \
                self.assertRaisesRegex(ValueError, "work_mem"):
            paired.verify_plan(paired.read(output / "campaign.json"), remote, job, REVISION)
