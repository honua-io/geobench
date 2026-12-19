"""Production logging must be pinned and independently readable on every GeoServer."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import geoserver_logging as logging

SETTINGS = "/geoserver/rest/logging.xml"
RESOURCE = "/geoserver/rest/resource/logs/PRODUCTION_LOGGING.xml"
PROFILE = b"<synthetic-stock-profile/>"
ACTIVE = (b"<logging><level>PRODUCTION_LOGGING.xml</level>"
          b"<stdOutLogging>true</stdOutLogging></logging>")
EXPECTED = {
    "profile": "geoserver-production-v1",
    "level": "PRODUCTION_LOGGING.xml",
    "stdOutLogging": True,
    "sha256": "d3ab7d61a32dad96d7b597f9cb33af9ec60f1028ec196c5eb85ee6c57d0f791e",
}


class TestGeoServerLogging(unittest.TestCase):
    def test_explicit_logging_overrides_conflict_with_the_rest_readback(self):
        harmless = "-Xmx2g -XX:+UseG1GC -Dlog4j2.formatMsgNoLookups=true -DRELINQUISH_LOG4J_CONTROL=false"
        logging.require_geoserver_logging(EXPECTED, extra_java_opts=harmless)
        logging.require_geoserver_logging_env(
            [f"EXTRA_JAVA_OPTS={harmless}", "RELINQUISH_LOG4J_CONTROL=false",
             "GEOSERVER_ADMIN_PASSWORD=-Dlog4j2.configurationFile=secret"])
        for override in ["-DRELINQUISH_LOG4J_CONTROL=true", "-DRELINQUISH_LOG4J_CONTROL='TRUE'",
                         "-Dlog4j.configurationFile=secret", "-Dlog4j2.configurationFile=secret",
                         "-Dlog4j.configuration=secret", '"-Dlog4j2.configurationFactory=secret"']:
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "logging") as error:
                logging.require_geoserver_logging(EXPECTED, extra_java_opts=f"-Xms2g {override} -Xmx2g")
            self.assertNotIn("secret", str(error.exception))
        for entry in ["RELINQUISH_LOG4J_CONTROL=true", "LOG4J_CONFIGURATION_FILE=secret",
                      "LOG4J2_CONFIGURATION_FILE=secret", *(
                          key + "=-Xms2g -Dlog4j2.configurationFile=secret"
                          for key in ("EXTRA_JAVA_OPTS", "JAVA_OPTS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS",
                                      "_JAVA_OPTIONS", "CATALINA_OPTS")
                      )]:
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "logging") as error:
                logging.require_geoserver_logging_env([entry])
            self.assertNotIn("secret", str(error.exception))

    def test_standard_metadata_cannot_override_live_logging(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for phase in ("before", "after"):
                (directory / f"geoserver-logging-{phase}.json").write_text(json.dumps(EXPECTED))
            config = {"logging_profile": EXPECTED["profile"], "extra_java_opts": "-Xmx2g"}
            metadata = {"server_tuning": {"geoserver": config}}
            self.assertEqual(logging.verified_geoserver_logging(directory, metadata), EXPECTED)
            for value in ("-DRELINQUISH_LOG4J_CONTROL=true", None):
                config["extra_java_opts"] = value
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "logging"):
                    logging.verified_geoserver_logging(directory, metadata)

    def test_standard_runner_never_certifies_old_results_or_overwrites_receipts(self):
        for name in ("geoserver-pagination-run1.json", "geoserver-logging-before.json", "geoserver-logging-after.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                results = root / "results" / "existing"
                results.mkdir(parents=True)
                (results / name).write_text("prior")
                runner = root / "scripts" / "run-benchmark.sh"
                runner.parent.mkdir()
                runner.write_bytes((ROOT / "scripts" / runner.name).read_bytes())
                env = {"PATH": os.defpath, "RESULT_TIMESTAMP": "existing", "RESUME_EXISTING": "1",
                       "SERVERS": "honua geoserver", "TESTS": "pagination"}
                result = subprocess.run(["bash", runner], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2)
                self.assertIn("fresh result directory", result.stderr)
                self.assertEqual((results / name).read_text(), "prior")

    def test_receipt_requires_exact_stock_profile_and_diagnostics(self):
        card = json.loads((ROOT / "system-cards/geoserver.json").read_text())
        self.assertEqual(card["logging"], EXPECTED)
        logging.require_geoserver_logging(EXPECTED)
        for invalid in [None, "PRODUCTION_LOGGING", {}, {**EXPECTED, "password": "secret"},
                        {**EXPECTED, "profile": "geoserver-production-v0"},
                        {**EXPECTED, "sha256": "0" * 64}, {**EXPECTED, "level": "DEFAULT_LOGGING"},
                        {**EXPECTED, "stdOutLogging": False}, {**EXPECTED, "stdOutLogging": 1}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                logging.require_geoserver_logging(invalid)

    def server(self):
        requests = []
        replies = {
            ("GET", RESOURCE): (200, PROFILE),
            ("GET", SETTINGS): (200, ACTIVE),
            ("PUT", "/geoserver/rest/logging"): (200, b""),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                key = self.command, self.path
                requests.append((*key, self.headers, self.rfile.read(int(self.headers.get("Content-Length", 0)))))
                status, body = replies.get(key, (404, b""))
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/different")
                self.end_headers()
                self.wfile.write(body)

            do_PUT = do_GET

            def log_message(self, *args):
                pass

        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", requests, replies

    def test_configure_only_stock_profile_recheck_and_read_only_by_default(self):
        base, requests, _ = self.server()
        digest = hashlib.sha256(PROFILE).hexdigest()
        with patch.object(logging, "PROFILE_SHA256", digest):
            receipt = logging.geoserver_logging(base, "pass word", user="custom", configure=True)
            self.assertEqual(receipt, {**EXPECTED, "sha256": digest})
            logging.require_geoserver_logging(receipt)
            self.assertEqual([(m, p) for m, p, *_ in requests], [
                ("GET", RESOURCE), ("PUT", "/geoserver/rest/logging"), ("GET", SETTINGS), ("GET", RESOURCE)
            ])
            self.assertEqual(requests[1][2].get_content_type(), "application/xml")
            self.assertEqual(requests[1][3], ACTIVE)
            for _, _, headers, _ in requests:
                self.assertEqual(headers["Authorization"], "Basic " + base64.b64encode(b"custom:pass word").decode())
            requests.clear()
            self.assertEqual(logging.geoserver_logging(base + "/", "secret"), receipt)
            self.assertEqual([(m, p) for m, p, *_ in requests], [("GET", SETTINGS), ("GET", RESOURCE)])

    def test_rejects_altered_stock_bytes_before_enabling_or_during_reuse(self):
        base, requests, _ = self.server()
        for configure in (False, True):
            with self.subTest(configure=configure), self.assertRaises(ValueError):
                logging.geoserver_logging(base, "secret", configure=configure)
        self.assertFalse(any(method == "PUT" for method, *_ in requests))

    def test_drift_or_ignored_put_rejected_and_no_redirects(self):
        base, requests, replies = self.server()
        self.enterContext(patch.object(logging, "PROFILE_SHA256", hashlib.sha256(PROFILE).hexdigest()))
        for status, body in [
            (200, b"malformed"), (200, b"<logging/>"),
            (200, ACTIVE.replace(b"PRODUCTION_LOGGING.xml", b"DEFAULT_LOGGING")),
            (200, ACTIVE.replace(b"true", b"false")),
            (200, ACTIVE.replace(b"<level>", b"<level>DEFAULT_LOGGING</level><level>")),
            (200, ACTIVE.replace(b"<stdOutLogging>", b"<stdOutLogging>false</stdOutLogging><stdOutLogging>")),
            (200, ACTIVE.replace(b"<logging>", b"<other>").replace(b"</logging>", b"</other>")),
            (200, ACTIVE + b" " * 100_000), (302, b""), (401, b"secret"), (500, b"secret")
        ]:
            replies["GET", SETTINGS] = status, body
            with self.subTest(status=status, body=body[:100]), self.assertRaises(ValueError) as raised:
                logging.geoserver_logging(base, "secret", configure=True)
            self.assertNotIn("secret", str(raised.exception))
        self.assertFalse(any(path == "/different" for _, path, *_ in requests))

    def test_adapter_stops_before_workspace_when_logging_cannot_be_verified(self):
        base, requests, replies = self.server()
        replies["GET", RESOURCE] = 401, b"supersecret"
        result = subprocess.run(
            ["bash", str(ROOT / "adapters/geoserver/setup.sh")],
            env={"PATH": os.environ["PATH"], "GS_URL": base, "GEOSERVER_ADMIN_PASSWORD": "supersecret"},
            text=True, capture_output=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([(m, p) for m, p, *_ in requests], [("GET", RESOURCE)])
        self.assertEqual(requests[0][2]["Authorization"], "Basic " + base64.b64encode(b"admin:supersecret").decode())
        self.assertIn("401", result.stderr)
        self.assertNotIn("supersecret", result.stderr + result.stdout)
