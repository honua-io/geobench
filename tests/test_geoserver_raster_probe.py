"""Interleaved raster diagnostics must catch errors even when HTTP status is 200."""

import hashlib
import importlib
import io
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
probe = importlib.import_module("probe-geoserver-raster")


class RasterProbe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.urls = probe.requests("wms")
        self.events = self.root / "events.ndjson"
        image = b"PNG fixture"
        digest = hashlib.sha256(image).hexdigest()
        (self.root / f"{digest}.body").write_bytes(image)
        first, second, third = self.urls
        self.rows = [[c, i, 0.5, product, 200, "image/png", digest, len(image)]
                     for c, i, product in [(-1, -1, first), (-1, -1, second), (-1, -1, third),
                                           (1, 1, second), (0, 0, first), (0, 2, second), (1, 3, third)]]

    def replay(self):
        self.events.write_text("".join(json.dumps(row) + "\n" for row in self.rows))
        return probe.verify(self.root, self.urls, 2, 4, {})

    def test_reused_body_checked_against_each_product(self):
        with patch.object(probe.wms, "audit_png", side_effect=[
                {"nonopaque_pixels": 0, "max_error": 1, "min_gray": 2, "max_gray": 7},
                ValueError("bad second image"), ValueError("bad third image")]) as check:
            report = self.replay()
        self.assertEqual(3, check.call_count)
        self.assertEqual(5, report["failed"])  # two references and three requests
        self.assertEqual(2, report["failures"]["load reduce256@1830 200 png: bad second image"])

    def test_incomplete_reordered_or_mislabeled_stream_fails(self):
        with patch.object(probe, "check_body", return_value=None):
            self.assertEqual(0, self.replay()["failed"])
            for column, bad in [(0, 0), (1, 1), (2, -1), (3, "mercator256@0"), (6, "../"), (7, 2)]:
                with self.subTest(column=column):
                    old = self.rows[-1][column]
                    self.rows[-1][column] = bad
                    with self.assertRaises(ValueError):
                        self.replay()
                    self.rows[-1][column] = old
            self.rows.pop()
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                self.replay()

    def test_http_and_body_integrity(self):
        self.rows[-1][5] = "application/xml"
        self.rows[-2][4] = 500
        with patch.object(probe.wms, "audit_png", return_value={
                "nonopaque_pixels": 0, "max_error": 0, "min_gray": 0, "max_gray": 7}):
            self.assertEqual(2, self.replay()["failed"])
            next(self.root.glob("*.body")).write_bytes(b"PNG corrupt")
            with self.assertRaisesRegex(ValueError, "digest"):
                self.replay()

    def test_tiff_pixel_mask_grid(self):
        self.assertIn("SCALEFACTOR=128", probe.requests("wcs")["small"])
        band = {"dtype": "int16", "sample_sha256": "a", "mask_sha256": "b"}
        grid = [0, 1, 0, 0, 0, -1]
        sources = {"small": {"output_size": 256, "band": band, "transform": grid}}
        pixels = {"status": "decoded", "bands": [band], "transform": grid, "crs": "EPSG:4326"}
        for change, reason in [({}, None), ({"crs": None}, "grid"), ({"transform": [1] * 6}, "grid"),
                               ({"bands": [dict(band, sample_sha256="c")]}, "samples_or_mask"),
                               ({"bands": [dict(band, mask_sha256="c")]}, "samples_or_mask")]:
            with patch.object(probe, "decoded_raster_pixels", return_value={**pixels, **change}):
                self.assertEqual(reason, probe.check_body("small", b"", 200, "image/tiff", sources))

    def test_unavailable_endpoint_stops_before_load_and_preserves_evidence(self):
        with patch.object(probe.http.client, "HTTPConnection") as conn:
            conn.return_value.request.side_effect = ConnectionError("test transport error")
            with self.assertRaisesRegex(ValueError, "Preflight failed"):
                probe.capture(self.root / "new", self.urls, 8080, 2, 5)
            self.assertEqual(1, conn.return_value.request.call_count)
            self.assertEqual(1, len(list((self.root / "new").glob("*.body"))))
            with self.assertRaises(FileExistsError):
                probe.capture(self.root / "new", self.urls, 8080, 2, 5)

    def test_loopback_capture_detects_intermittent_wrong_pixels(self):
        try:
            from PIL import Image
            importlib.import_module("numpy")
        except ImportError:
            self.skipTest("WMS raster decoder unavailable")
        bodies = {}
        for product, url in self.urls.items():
            name, offset = product.split("@")
            samples = probe.wms.expected_gray(name, int(offset))
            stream = io.BytesIO()
            Image.fromarray(samples.astype("uint8")).save(stream, format="PNG")
            bodies[url] = stream.getvalue()

        first, second, _ = bodies

        class Endpoint(BaseHTTPRequestHandler):
            def do_GET(self):
                body = bodies[self.path]
                if self.path == first:
                    self.server.visits += 1
                    if self.server.visits == 2:
                        body = bodies[second]
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        path = self.root / "live"
        with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
            server.visits = 0
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                probe.capture(path, self.urls, server.server_port, 2, 5)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(self.urls, json.loads((path / "requests.json").read_text()))
        result = probe.verify(path, self.urls, 2, 5, {})
        self.assertEqual(1, result["failed"])
        self.assertIn("load mercator256@0 200 png: unexpected grayscale values", result["failures"])
