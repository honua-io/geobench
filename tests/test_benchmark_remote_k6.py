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

            payload = b'{"metrics":{"http_reqs":{"count":1000}}}'

            def transport(command, **kwargs):
                if command[0] == "scp" and command[-2].startswith("load:"):
                    Path(command[-1]).write_bytes(payload)
                return subprocess.CompletedProcess(command, 0)

            with patch.object(subprocess, "check_output", side_effect=[
                    "sut-engine", f"load-boot\nload-engine 8\n1000\n1000\n{digest}\n",
                    hashlib.sha256(payload).hexdigest() + "  -\n"]) as probe, \
                    patch.object(subprocess, "run", side_effect=transport), \
                    patch.object(remote, "monitor", return_value=(0, {"samples": [1]})) as monitor:
                self.assertEqual(remote.main(args), 0)
            ssh, name, command, cpus = monitor.call_args.args
            digest_command = probe.call_args.args[0]
            self.assertEqual(digest_command[:-1], ssh)
            self.assertIn("sha256sum", digest_command[-1])
            self.assertIn(f"/tmp/{name}/results/summary.json", digest_command[-1])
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


class LogSealTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / "honua-wms-getmap-run1.json"
        self.output.write_bytes(b'{"metrics":{"http_reqs":{"count":42}}}\n')
        self.log = self.output.with_suffix(".log")
        self.log.write_bytes(b"start\r\nPOINT_MAP sample\nchecks: 100%\ntrailer\xff")
        self.path = self.output.parent / "generators" / self.output.name
        self.path.parent.mkdir()
        self.receipt = {"server": "honua", "suite": "wms-getmap", "run": 1, "k6_status": 0,
                        "summary_sha256": hashlib.sha256(self.output.read_bytes()).hexdigest()}
        self.path.write_text(json.dumps(self.receipt))

    def test_seal_once_over_all_log_bytes_without_ssh(self):
        with patch.object(remote, "generator_config") as config:
            self.assertEqual(remote.main(["seal-log", "--output", str(self.output)]), 0)
            config.assert_not_called()
        sealed = self.path.read_bytes()
        self.assertEqual(json.loads(sealed),
                         {**self.receipt, "log_sha256": hashlib.sha256(self.log.read_bytes()).hexdigest()})
        self.log.write_bytes(b"replacement")
        with self.assertRaisesRegex(ValueError, "already"):
            remote.seal_log(self.output)
        self.assertEqual(self.path.read_bytes(), sealed)

    def test_invalid_status_digest_or_prior_seal_keeps_original_receipt(self):
        for change in ({"k6_status": 99}, {"k6_status": False}, {"k6_status": None},
                       {"summary_sha256": "0" * 64}, {"log_sha256": None}):
            with self.subTest(change=change):
                original = json.dumps({**self.receipt, **change})
                self.path.write_text(original)
                with self.assertRaises(ValueError):
                    remote.seal_log(self.output)
                self.assertEqual(self.path.read_text(), original)

    def test_incomplete_capture_is_not_sealed(self):
        self.log.unlink()
        with self.assertRaises(FileNotFoundError):
            remote.seal_log(self.output)
        self.log.touch()
        with self.assertRaisesRegex(ValueError, "empty"):
            remote.seal_log(self.output)
        self.assertEqual(json.loads(self.path.read_bytes()), self.receipt)

    def test_runner_checks_k6_and_tee_before_sealing_only_standard_remote_logs(self):
        # Exercise the real pipeline with a fake k6 and no Compose stack.
        runner = (SCRIPTS / "run-benchmark.sh").read_text()
        start = runner.index('set +e\n      "${K6_COMMAND[@]}"')
        pipeline = runner[start:runner.index("\n    done", start)]
        setup = r"""
set -euo pipefail
K6_COMMAND=(fake_k6)
RASTER_IO_PATH=""
FAILED_RUNS=0
fake_k6() { echo 'unfiltered line'; echo 'last line' >&2; return "$K6_STATUS"; }
tee() { command tee "$@" && return "$TEE_STATUS"; }
result_file_successful() { return "$SUMMARY_STATUS"; }
"""
        for host, k6, tee, summary in (("load", 0, 0, 0), ("load", 99, 0, 0), ("load", 0, 1, 0),
                                       ("load", 0, 0, 1), ("", 0, 0, 0)):
            with self.subTest(host=host, k6=k6, tee=tee, summary=summary):
                self.path.write_text(json.dumps(self.receipt))
                env = dict(PATH=os.environ["PATH"], SCRIPT_DIR=str(SCRIPTS), HOST_RESULT_PATH=str(self.output),
                           GEOBENCH_GENERATOR_HOST=host, K6_STATUS=str(k6), TEE_STATUS=str(tee),
                           SUMMARY_STATUS=str(summary))
                result = subprocess.run(["bash", "-c", setup + pipeline], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, int(bool(k6 or tee or summary)), result.stderr)
                receipt = json.loads(self.path.read_bytes())
                if host and not (k6 or tee or summary):
                    self.assertEqual(receipt["log_sha256"], hashlib.sha256(b"unfiltered line\nlast line\n").hexdigest())
                else:
                    self.assertEqual(receipt, self.receipt)
