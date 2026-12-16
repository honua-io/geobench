import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wait-for-healthy.sh"


class WaitForHealthyTests(unittest.TestCase):
    def probe(self, running, **environment):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls"
            for command, body in {
                "docker": """
echo "$@" >>calls
if [ "$4" = ps ]; then
    printf '%s\\n' "$RUNNING"
    exit "${PS_RC:-0}"
fi
exit "${DB_RC:-0}"
""",
                "curl": 'echo "$@" >>calls; exit "${HTTP_RC:-0}"',
                "sleep": "exit 0",
            }.items():
                stub = Path(tmp) / command
                stub.write_text("#!/bin/sh\n" + body + "\n")
                stub.chmod(0o755)
            result = subprocess.run(
                ["bash", str(SCRIPT)],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=5,
                env={
                    "PATH": tmp + os.pathsep + os.environ["PATH"],
                    "TIMEOUT": "1",
                    "RUNNING": running,
                    **environment,
                },
            )
            return result.returncode, log.read_text()

    def test_each_profile_uses_its_own_db_and_service(self):
        rc, calls = self.probe(
            "postgis-honua\nhonua\npostgis-geoserver\ngeoserver\npostgis-qgis\nqgis-server\nk6",
            HONUA_PORT="9991",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls.count(" ps "), 1)
        for profile in ("honua", "geoserver", "qgis"):
            self.assertIn(
                f"--profile {profile} exec -T postgis-{profile} pg_isready -h 127.0.0.1",
                calls,
            )
        for url in (
            "9991/healthz/live",
            "8082/geoserver/web/",
            "8083/wfs3/collections",
        ):
            self.assertIn("http://localhost:" + url, calls)

    def test_active_profile_only(self):
        rc, calls = self.probe("postgis-qgis\nqgis-server")
        self.assertEqual(rc, 0)
        self.assertEqual(calls.count("pg_isready"), 1)
        self.assertEqual(calls.count("http://"), 1)

    def test_incomplete_profiles_never_pass(self):
        for running in (
            "",
            "k6",
            "postgis-honua",
            "honua",
            "geoserver\npostgis-geoserver\npostgis-qgis",
        ):
            with self.subTest(running=running):
                rc, calls = self.probe(running)
                self.assertNotEqual(rc, 0)
                if running == "postgis-honua":
                    self.assertNotIn("http://", calls)

    def test_failed_service_checks_and_compose_errors_block_readiness(self):
        for error in ("DB_RC", "HTTP_RC", "PS_RC"):
            with self.subTest(error=error):
                rc, _ = self.probe("postgis-honua\nhonua", **{error: "1"})
                self.assertNotEqual(rc, 0)
