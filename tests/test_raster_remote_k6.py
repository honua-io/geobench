import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import raster_remote_k6 as remote


class RasterRemoteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / "honua-wcs-run1.json"
        self.config = remote.generator_config("tester@load", "192.0.2.10", remote.K6_IMAGE)
        self.args = Namespace(output=self.output, server="honua", suite="wcs", sut_port=18081, run=1)
        self.commands = []
        self.summary = {"metrics": {"http_reqs": {"count": 1}}}
        self.source_digest = None
        self.k6_status = 0
        self.route_status = 0
        self.copy_status = 0
        self.upload_status = 0
        self.cleanup_status = 0

        for server in ("honua", "geoserver"):
            path = self.output.parent / f"{server}-response-shapes.json"
            path.write_text(json.dumps({"server": server, "entries": [
                {"suite": suite, "request": "small", "sha256": sha * 64, "window_mode": "aligned",
                 "image_format": "tiff", "status": 200, "raster_header_valid": True,
                 "decoded_pixels": {"status": "decoded"}}
                for suite, sha in (("wcs", "a"), ("cog-export", "b"))
            ]}))

    def test_preflight_must_cover_exactly_the_selected_products(self):
        path = self.output.parent / "honua-response-shapes.json"
        entry = json.loads(path.read_bytes())["entries"][0]
        for entries in ([], [entry, entry], [dict(entry, sha256="invalid")],
                        [dict(entry, request="hd512")], [dict(entry, decoded_pixels=None)],
                        [dict(entry, status=500)], [dict(entry, window_mode="moving")]):
            path.write_text(json.dumps({"server": "honua", "entries": entries}))
            with self.assertRaises(ValueError):
                self.run_workload()
        path.write_text(json.dumps({"server": "geoserver", "entries": [entry]}))
        with self.assertRaises(ValueError):
            self.run_workload()
        self.assertFalse(self.commands)

    def test_moving_exports_do_not_reuse_static_hashes(self):
        with patch.dict(os.environ, {"RASTER_WINDOW_MODE": "moving"}, clear=True), patch.object(remote, "run_k6") as k6:
            remote.run(self.args, self.config)
        self.assertNotIn("GEOBENCH_RASTER_BODY_SHA256", k6.call_args.args[6])
        self.assertNotIn("raster_body_sha256", k6.call_args.args[0])

    def transport(self, cmd, **kwargs):
        self.commands.append(cmd)
        code = 0
        if cmd[0] == "scp":
            if cmd[-1].endswith("/tests/"):
                code = self.upload_status
            else:
                Path(cmd[-1]).write_text(json.dumps(self.summary))
                code = self.copy_status
        elif cmd[-1].startswith("docker run"):
            code = self.route_status if "GEOBENCH_RASTER_ROUTE_PROBE=1" in cmd[-1] else self.k6_status
        elif cmd[-1].startswith("docker rm"):
            code = self.cleanup_status
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, cmd)
        return subprocess.CompletedProcess(cmd, code)

    def run_workload(self, remote_engine="other-engine", remote_cpus=16):
        digest = self.source_digest or hashlib.sha256(json.dumps(self.summary).encode()).hexdigest()
        env = {"WCS_COVERAGE": "qualified:layer with spaces", "RASTER_WINDOW_MODE": "aligned",
               "COG_EXPORT_FORMAT": "geotiff", "COG_EXPORT_SCENARIOS": "small", "WCS_SCENARIOS": "small",
               "HONUA_URL": "http://localhost:8081", "HONUA_API_KEY": "should-never-be-forwarded"}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(remote.subprocess, "check_output", side_effect=[
                    "local-engine\n", f"other-boot\n{remote_engine} {remote_cpus}\n1001\n1002\nsha256:{'e' * 64}\n",
                    digest + "  -\n"]), \
                patch.object(remote.subprocess, "run", side_effect=self.transport):
            return remote.run(self.args, self.config)

    def next_attempt(self):
        self.args.run += 1
        self.output = self.output.with_name(f"honua-wcs-run{self.args.run}.json")
        self.args.output = self.output
        self.commands.clear()

    def assert_retained(self, errors):
        stage = self.commands[0][-1].split()[-1]
        self.assertIn("docker rm -f " + Path(stage).name, self.commands[-1][-1])
        self.assertFalse(any("rm -rf" in cmd[-1] for cmd in self.commands))
        self.assertIn(Path(stage).name, errors.getvalue())
        self.assertIn(self.output.name, errors.getvalue())
        self.assertFalse(self.output.exists())
        receipt = json.loads((self.output.parent / "generators" / self.output.name).read_text())
        self.assertTrue(receipt["route_probe"]["passed"])
        self.assertNotIn("summary_sha256", receipt)

    def test_stages_workload_and_all_imports_and_returns_standard_summary(self):
        for suite, server in (("wcs", "honua"), ("cog-export", "geoserver")):
            with self.subTest(suite=suite):
                self.output = self.output.parent / f"{server}-{suite}-run1.json"
                self.args.output = self.output
                self.args.server, self.args.suite = server, suite
                self.commands.clear()
                self.assertEqual(self.run_workload(), 0)
                uploads = next(c for c in self.commands if c[0] == "scp" and c[-1].endswith("/tests/"))
                sources = {Path(arg) for arg in uploads if arg.endswith(".js")}
                self.assertIn(remote.TESTS / f"{suite}.js", sources)
                for source in sources:
                    for dep in re.findall(r'from "\./([^"]+)"', source.read_text()):
                        self.assertIn(remote.TESTS / dep, sources)
                probe, docker = [shlex.split(c[-1]) for c in self.commands if c[-1].startswith("docker run")]
                self.assertIn("GEOBENCH_RASTER_ROUTE_PROBE=1", probe)
                self.assertEqual(probe[probe.index("--max-redirects") + 1], "0")
                self.assertNotIn("--summary-export", probe)
                self.assertNotIn("GEOBENCH_RASTER_ROUTE_PROBE=1", docker)
                self.assertEqual(probe[probe.index("SERVER=" + server):], docker[docker.index("SERVER=" + server):])
                for flag in (remote.K6_IMAGE, "--pull=never", "--memory=4294967296", "--cpus=4", "1001:1002",
                             "--summary-export", "/results/summary.json", "RASTER_WINDOW_MODE=aligned",
                             "WCS_COVERAGE=qualified:layer with spaces", f"{server.upper()}_URL=http://192.0.2.10:18081",
                             f"SERVER={server}", f"test={suite}", f"/tests/{suite}.js"):
                    self.assertIn(flag, docker)
                self.assertFalse(any("should-never-be-forwarded" in arg or "localhost" in arg for arg in docker))
                self.assertIn("docker rm -f", self.commands[-1][-1])
                self.assertEqual(json.loads(self.output.read_text()), self.summary)
                receipt = json.loads((self.output.parent / "generators" / self.output.name).read_text())
                digests = {"small": ("a" if suite == "wcs" else "b") * 64}
                self.assertEqual(receipt["raster_body_sha256"], digests)
                self.assertEqual(receipt["summary_sha256"], hashlib.sha256(self.output.read_bytes()).hexdigest())
                self.assertEqual(receipt["k6_status"], 0)
                self.assertIn("GEOBENCH_RASTER_BODY_SHA256=" + json.dumps(digests, separators=(",", ":")), docker)
                self.assertEqual(receipt["k6_image"], remote.K6_IMAGE)
                self.assertNotEqual(receipt["generator_docker_id"], receipt["sut_docker_id"])
                self.assertEqual(receipt["generator_engine_cpus"], 16)
                self.assertEqual(receipt["route_probe"], {"passed": True, "verified_requests": 1,
                                                         "server": server, "suite": suite})
        self.assertEqual(len(list(self.output.parent.glob("*-run*.json"))), 2)

    def test_threshold_exit_retains_diagnostic_summary(self):
        self.k6_status = 99
        self.assertEqual(self.run_workload(), 99)
        self.assertEqual(json.loads(self.output.read_text()), self.summary)
        receipt = json.loads((self.output.parent / "generators" / self.output.name).read_text())
        self.assertEqual(receipt["k6_status"], 99)
        self.assertEqual(receipt["summary_sha256"], hashlib.sha256(self.output.read_bytes()).hexdigest())
        self.assertIn("rm -rf", self.commands[-1][-1])

    def test_unconfirmed_remote_exit_never_installs_a_matching_summary(self):
        for status in (255, -15, 137, 1):
            with self.subTest(status=status):
                self.k6_status = status
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(self.run_workload(), status)
                self.assertFalse(any(c[0] == "scp" and c[-2].startswith("tester@load:") for c in self.commands))
                self.assert_retained(errors)
                receipt = json.loads((self.output.parent / "generators" / self.output.name).read_text())
                self.assertEqual(receipt["k6_status"], status)
            self.next_attempt()

    def test_failed_route_prevents_timed_requests_and_receipt(self):
        self.route_status = 99
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_workload()
        self.assertFalse(any("--summary-export" in c[-1] for c in self.commands))
        self.assertFalse(self.output.exists())
        self.assertFalse((self.output.parent / "generators" / self.output.name).exists())
        self.assertIn("docker rm -f", self.commands[-1][-1])

    def test_generator_headroom_quota(self):
        self.config = remote.generator_config("load", "sut", remote.K6_IMAGE, 8)
        with self.assertRaisesRegex(ValueError, "fewer CPUs"):
            self.run_workload(remote_cpus=4)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.run_workload(remote_cpus=8), 0)
        for cmd in self.commands:
            if cmd[-1].startswith("docker run"):
                self.assertIn("--cpus=8", cmd[-1])
        for invalid in (0, -2, 0.5, "2;false"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "positive integer"):
                remote.generator_config("load", "sut", remote.K6_IMAGE, invalid)

    def test_cleanup_failure_preserves_threshold_exit_but_fails_an_otherwise_successful_run(self):
        self.cleanup_status = 255
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_workload()
        self.next_attempt()
        self.k6_status = 99
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(self.run_workload(), 99)
        self.assertIn("cleanup also failed", errors.getvalue())

    def test_harness_refuses_to_relabel_preexisting_measurements(self):
        with tempfile.TemporaryDirectory() as temp:
            results = Path(temp) / "results/reused"
            results.mkdir(parents=True)
            (results / "local-wcs-run1.json").write_text("{}")
            scripts = Path(temp) / "scripts"
            scripts.mkdir()
            harness = scripts / "run-benchmark.sh"
            harness.write_bytes((SCRIPTS / "run-benchmark.sh").read_bytes())
            env = dict(os.environ, GEOBENCH_RASTER_GENERATOR_HOST="load", GEOBENCH_RASTER_SUT_HOST="sut",
                       RESULT_TIMESTAMP="reused", SERVERS="honua", TESTS="wcs", RESUME_EXISTING="1", BENCHMARK_MODE="")
            result = subprocess.run(["bash", harness], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("fresh result directory", result.stderr)

    def test_copy_failures_leave_no_partial_summary_or_success(self):
        self.copy_status = 23
        with redirect_stderr(StringIO()) as errors, self.assertRaises(subprocess.CalledProcessError) as failure:
            self.run_workload()
        self.assertEqual(failure.exception.returncode, 23)
        self.assert_retained(errors)
        self.next_attempt()
        self.k6_status = 99
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(self.run_workload(), 99)
            self.assert_retained(errors)
            self.next_attempt()
            self.copy_status = 0
            self.summary = {"metrics": {}}
            self.assertEqual(self.run_workload(), 99)
        self.assertIn("no metrics", errors.getvalue())
        self.assert_retained(errors)

    def test_valid_json_with_different_metrics_is_not_transferred(self):
        self.source_digest = hashlib.sha256(b'{"metrics":{"http_reqs":{"count":2}}}').hexdigest()
        with redirect_stderr(StringIO()) as errors, self.assertRaisesRegex(ValueError, "transfer mismatch"):
            self.run_workload()
        self.assert_retained(errors)

    def test_empty_summary_retains_remote_stage_but_failed_upload_cleans_it(self):
        self.summary = {"metrics": {}}
        with redirect_stderr(StringIO()) as errors, self.assertRaisesRegex(ValueError, "no metrics"):
            self.run_workload()
        self.assert_retained(errors)
        self.next_attempt()
        self.upload_status = 1
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_workload()
        self.assertFalse(any(c[-1].startswith("docker run") for c in self.commands))
        self.assertIn("docker rm -f", self.commands[-1][-1])
        self.assertIn("rm -rf", self.commands[-1][-1])

    def test_same_engine_refused_before_staging(self):
        with self.assertRaisesRegex(ValueError, "separate host and Docker engine"):
            self.run_workload(remote_engine="local-engine")
        self.assertEqual(self.commands, [])

    def test_config_rejects_unusable_hosts_and_unpinned_image(self):
        for host, sut, image in (("-i", "sut", remote.K6_IMAGE), ("load", None, remote.K6_IMAGE),
                                 ("load", "localhost.", remote.K6_IMAGE), ("load", "::1", remote.K6_IMAGE),
                                 ("load", "0.0.0.0", remote.K6_IMAGE), ("load", "sut", "grafana/k6:latest")):
            with self.subTest(host=host, sut=sut, image=image), self.assertRaises(ValueError):
                remote.generator_config(host, sut, image)
        self.assertEqual(remote.generator_config("load", "2001:db8::1", remote.K6_IMAGE)["sut_host"], "[2001:db8::1]")
