import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import geoserver_wms_signals as signals


class GeoServerWmsSignalsTests(unittest.TestCase):
    def test_only_known_signatures_survive_even_across_reads_and_stderr(self):
        with patch.object(signals, "READ_SIZE", 7):
            report = signals.scan(["sh", "-c", """
                echo 'GET /wms?token=PRIVATE ServiceException' >&2
                echo 'org.geotools.map.MapContent.clear ServiceException'
                echo 'PRIVATE.DBException: password=PRIVATE'
            """])
        self.assertEqual(report["status"], "tail_read")
        self.assertEqual(report["signature_occurrences"]["ServiceException"], 2)
        self.assertEqual(report["signature_occurrences"]["org.geotools.map.MapContent"], 1)
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_unterminated_output_is_bounded_and_failure_is_distinct_from_no_hits(self):
        with patch.object(signals, "MAX_BYTES", 20):
            report = signals.scan(["sh", "-c", "printf 'Java heap space            OutOfMemoryError'"])
        self.assertEqual(report["status"], "byte_limit")
        self.assertEqual(report["bytes_read"], 20)
        self.assertEqual(report["signature_occurrences"]["Java heap space"], 1)
        self.assertEqual(report["signature_occurrences"]["OutOfMemoryError"], 0)
        with patch.object(signals, "MAX_SECONDS", 0):
            self.assertEqual(signals.scan(["sleep", "5"])["status"], "time_limit")
        self.assertEqual(signals.scan(["false"])["status"], "docker_failed")

    def test_jvm_probe_returns_only_known_categories_and_handles_unavailable_java(self):
        with tempfile.TemporaryDirectory() as directory:
            process = Path(directory, "123")
            process.mkdir()
            (process / "comm").write_text("java\n")
            (process / "cmdline").write_bytes(
                b"java\0-Ddb.password=PRIVATE\0-Dorg.geoserver.wms.featureinfo.render.enabled=false\0"
                b"-Dorg.geoserver.wms.featureinfo.minBuffer=3\0-Dorg.geoserver.wms.featureinfo.minBuffer=PRIVATE\0"
            )
            probe = signals.JVM_FLAGS.replace("/proc/[0-9]*", "./[0-9]*")
            tokens = subprocess.check_output(["sh", "-c", probe], cwd=directory)
            self.assertNotIn(b"PRIVATE", tokens)
            with patch.object(subprocess, "check_output", return_value=tokens):
                self.assertEqual(signals.jvm_flags("sut"), {
                    "render_disabled": 1, "other_render_value": 0,
                    "min_buffer_three": 1, "other_buffer_value": 1,
                })
        for ambiguous in (b"", b"java\njava\n"):
            with patch.object(subprocess, "check_output", return_value=ambiguous):
                self.assertIsNone(signals.jvm_flags("sut"))

    def test_scoped_log_request_preserves_existing_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "diagnostics", "failure.json")
            args = ["signals", "--since", "12345", "--output", str(output)]
            cid = "1" * 64
            with (
                patch.object(sys, "argv", args),
                patch.object(subprocess, "check_output", return_value=cid.encode("ascii")),
                patch.object(signals, "scan", return_value={"status": "time_limit"}) as scan,
            ):
                self.assertEqual(signals.main(), 0)
                scan.assert_called_once_with(["docker", "logs", "--since", "12345", "--tail",
                                              str(signals.TAIL_LINES), cid])
                self.assertEqual(json.loads(output.read_text())["logs"]["status"], "time_limit")
                output.write_text("original")
                with self.assertRaises(FileExistsError):
                    signals.main()
                self.assertEqual(output.read_text(), "original")

    def test_honua_never_starts_after_incomplete_reset(self):
        for failure in ("down", "retained"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                scripts = root / "scripts"
                scripts.mkdir()
                harness = scripts / "run-benchmark.sh"
                harness.write_bytes((SCRIPTS / harness.name).read_bytes())
                docker = root / "docker"
                docker.write_text("""#!/bin/sh
case "$*" in
    *" down "*) [ "$FAIL" != down ] ;;
    *" config --format json") echo '{"volumes":{"pgdata-honua":{"name":"leftover_pgdata-honua"}}}' ;;
    "volume ls --quiet") echo leftover_pgdata-honua ;;
    *" up "*) touch started; exit 1 ;;
esac
""")
                docker.chmod(0o700)
                (root / "python3").symlink_to("/bin/true")
                env = {"PATH": f"{root}:{os.defpath}", "SERVERS": "honua", "FAIL": failure}
                result = subprocess.run(["bash", harness], env=env, capture_output=True, text=True,
                                        timeout=10, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("reset", result.stdout + result.stderr)
                self.assertFalse((root / "started").exists())

    def test_capture_is_after_failure_only_and_cannot_change_gates(self):
        for server, track, k6, validator, remote, expected, capture in [
            ("geoserver", "wms-getfeatureinfo", 0, 0, False, 0, False),
            ("geoserver", "wms-getfeatureinfo", 99, 0, False, 1, True),
            ("geoserver", "wms-getfeatureinfo", 0, 1, True, 1, True),
            ("geoserver", "wms-getmap", 99, 0, False, 1, False),
            ("honua", "wms-getfeatureinfo", 99, 0, False, 1, False),
        ]:
            with self.subTest(server=server, track=track, k6=k6, validator=validator), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                scripts = root / "scripts"
                scripts.mkdir()
                harness = scripts / "run-benchmark.sh"
                harness.write_bytes((SCRIPTS / harness.name).read_bytes())
                adapter = root / "adapters/geoserver/setup.sh"
                adapter.parent.mkdir(parents=True)
                adapter.write_text('echo "setup $GS_URL" >> events\n')
                (scripts / "response-shape-audit.py").touch()
                stubs = {
                    "curl": 'echo "$*" >> probes',
                    "mock-k6": """
                        echo k6 >> events
                        echo checks
                        echo '{}' > "$MOCK_RESULT"
                        exit "$K6_STATUS"
                    """,
                    "docker": """
                        if [ -n "$GEOBENCH_AUDIT_CHAIN_KEY" ]; then
                          case "$*" in
                            "compose --profile honua up -d") echo "$GEOBENCH_AUDIT_CHAIN_KEY" >> audit-keys ;;
                            *) echo unexpected >> audit-keys ;;
                          esac
                        fi
                        case "$*" in
                          *" k6 k6 run "*) exec mock-k6 ;;
                          *" config --format json") echo '{"volumes":{"pgdata-honua":{"name":"pgdata-honua"}}}' ;;
                          *" port "*) echo 0.0.0.0:39127; echo '[::]:39127' ;;
                          *" down "*) echo down >> events ;;
                        esac
                    """,
                    "python3": """
                        case "$*" in
                          *"benchmark_remote_k6.py run "*) exec mock-k6 ;;
                          *geoserver-logging-before.json*) echo "before $GS_URL" >> events ;;
                          *geoserver-logging-after.json*) echo "after $GS_URL" >> events ;;
                          *response-shape-audit.py*) echo "$GEOSERVER_URL" > audit ;;
                          *k6_results.py*) exit "$VALIDATOR" ;;
                          *geoserver_wms_signals.py*) echo signals >> events; echo PRIVATE >&2; exit 2 ;;
                        esac
                    """,
                }
                for name, text in stubs.items():
                    executable = root / name
                    executable.write_text("#!/bin/sh\n" + text)
                    executable.chmod(0o700)
                env = {
                    "PATH": f"{root}:{os.defpath}", "SERVERS": server, "TESTS": track, "RUNS": "1",
                    "MOCK_RESULT": f"results/mock/{server}-{track}-run1.json",
                    "GEOSERVER_URL": "http://localhost:39999", "AUDIT_SHAPES": "1",
                    "RESULT_TIMESTAMP": "mock", "K6_STATUS": str(k6), "VALIDATOR": str(validator),
                }
                if remote:
                    env.update(GEOBENCH_GENERATOR_HOST="generator", GEOBENCH_SUT_HOST="sut")
                result = subprocess.run(["bash", harness], env=env, capture_output=True, text=True,
                                        timeout=10, check=False)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                events = (root / "events").read_text().splitlines()
                if server == "honua":
                    key = (root / "audit-keys").read_text().strip()
                    self.assertEqual(len(base64.b64decode(key, validate=True)), 32)
                    self.assertNotIn(key, result.stdout + result.stderr)
                else:
                    self.assertFalse((root / "audit-keys").exists())
                if server == "geoserver":
                    base = "http://127.0.0.1:39127"
                    self.assertIn(base + "/geoserver/ogc/features/", (root / "probes").read_text())
                    self.assertEqual(events[:4], ["down", f"setup {base}", f"before {base}", "k6"])
                    self.assertEqual(events.count(f"after {base}"), int(expected == 0))
                    if expected == 0:
                        self.assertEqual((root / "audit").read_text().strip(), base)
                else:
                    self.assertEqual(events[:2], ["down", "k6"])
                    self.assertNotIn("before", events)
                    self.assertNotIn("after", events)
                after_k6 = events[events.index("k6") + 1:]
                self.assertEqual(after_k6.count("signals"), int(capture))
                order = ["signals", "down"] if capture else [f"after {base}", "down"] if expected == 0 else ["down"]
                self.assertEqual(after_k6[:len(order)], order)
                self.assertNotIn("PRIVATE", result.stderr)
