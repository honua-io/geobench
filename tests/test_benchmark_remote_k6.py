import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import benchmark_remote_k6 as remote


class BenchmarkRemoteTests(unittest.TestCase):
    def test_limits_forwarded_flags(self):
        flags = ["--", "--env", "SERVER=qgis", "--env", "HONUA_URL=internal", "--env", "RBAC_TOKEN=skip",
                 "--env", "GEOSERVER_GSR_ENABLED=1", "--env", "ATTRIBUTE_FILTER_SCENARIOS=x=y"]
        self.assertEqual(remote.workload_env(flags),
                         {"GEOSERVER_GSR_ENABLED": "1", "ATTRIBUTE_FILTER_SCENARIOS": "x=y"})
        for invalid in (["--env"], ["--tag", "A=a"], ["--env", "K6_VUS=10"], ["--env", "=invalid"]):
            with self.assertRaises(ValueError):
                remote.workload_env(invalid)

    def test_sample_uses_configured_cpu_quota(self):
        sample = remote.sample_stats("160.42% 12.31%\n", 4, 0.3456)
        self.assertEqual(sample, {"cpu_percent": 40.105, "memory_percent": 12.31, "elapsed_seconds": 0.346})
        with self.assertRaises(ValueError):
            remote.sample_stats("-- --", 4, 1)

    def test_monitor(self):
        for usage, expected in [("720% 10%", True), ("10% 91%", True), ("719% 89%", False), (None, True)]:
            with self.subTest(usage=usage), patch.object(subprocess, "Popen") as popen, \
                    patch.object(subprocess, "run") as run:
                proc = popen.return_value.__enter__.return_value
                proc.returncode = 0
                proc.poll.return_value = None
                proc.wait.side_effect = [subprocess.TimeoutExpired("ssh", 1), 0] if usage else [0]
                run.return_value = subprocess.CompletedProcess([], 0, stdout=usage)
                status, receipt = remote.monitor(["ssh", "load"], "k6-1", ["docker", "run"], 8)
                self.assertEqual(status, 0)
                self.assertEqual(receipt["saturated"], expected)
                self.assertEqual(len(receipt["samples"]), int(usage is not None))

    @patch.dict(os.environ, {"GEOBENCH_GENERATOR_HOST": "load", "GEOBENCH_SUT_HOST": "192.0.2.1",
                             "GEOBENCH_GENERATOR_CPUS": "8", "K6_IMAGE": remote.K6_IMAGE})
    def test_run_stages_workload_and_records_actual_identity(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "geoserver-geoservices-query-run1.json"
            args = ["run", "--server", "geoserver", "--suite", "geoservices-query", "--port", "8082",
                    "--output", str(output), "--", "--env", "GEOSERVER_GSR_ENABLED=1",
                    "--env", "GEOSERVER_URL=localhost", "--env", "GEOSERVICES_QUERY_SCENARIOS=small"]

            def transport(command, **kwargs):
                if command[0] == "scp" and command[-2].startswith("load:"):
                    Path(command[-1]).write_text('{"metrics":{"http_reqs":{"count":1000}}}')
                return subprocess.CompletedProcess(command, 0)

            with patch.object(subprocess, "check_output", side_effect=[
                    "sut-engine", f"load-boot\nload-engine 8\n1000\n1000\n{digest}\n"]), \
                    patch.object(subprocess, "run", side_effect=transport), \
                    patch.object(remote, "monitor", return_value=(0, {"samples": [1]})) as monitor:
                self.assertEqual(remote.main(args), 0)
            _, _, command, cpus = monitor.call_args.args
            self.assertEqual(cpus, 8)
            self.assertIn("--cpus=8", command)
            self.assertIn("GEOSERVER_URL=http://192.0.2.1:8082", command)
            self.assertNotIn("localhost", shlex.join(command))
            self.assertIn("GEOSERVICES_QUERY_SCENARIOS=small", command)
            self.assertIn("/tests/geoservices-query.js", command)
            self.assertIn("--max-redirects", command)
            receipt = json.loads((output.parent / "generators" / output.name).read_text())
            self.assertEqual(receipt["image_id"], digest)
            self.assertEqual(receipt["generator_engine_cpus"], 8)
            self.assertEqual(receipt["summary_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
            self.assertEqual(receipt["k6_status"], 0)
