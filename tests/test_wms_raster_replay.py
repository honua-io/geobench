"""Validation and request controls for the source raster WMS comparison."""

import hashlib
import importlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import numpy as np
    from PIL import Image
except ImportError:
    wms = None
else:
    wms = importlib.import_module("replay-wms-raster")


@unittest.skipIf(wms is None, "requires Pillow and NumPy")
class WmsRasterReplayTests(unittest.TestCase):
    def png(self, pixels):
        buffer = io.BytesIO()
        Image.fromarray(pixels.astype(np.uint8)).save(buffer, format="PNG")
        return buffer.getvalue()

    def test_aligned_requests(self):
        for product, (bbox, crs, size) in wms.WINDOWS.items():
            requests = [parse_qs(urlsplit(wms.route(arm, product)).query) for arm in wms.LAYERS]
            honua, geoserver = requests
            self.assertEqual(honua.pop("LAYERS"), ["default:bench_raster"])
            self.assertEqual(geoserver.pop("LAYERS"), ["geobench:bench_raster"])
            self.assertEqual(geoserver.pop("INTERPOLATIONS"), ["bilinear"])
            self.assertEqual(honua, geoserver)
            self.assertEqual(honua["CRS"], [crs])
            self.assertEqual(honua["WIDTH"], [str(size)])
            self.assertEqual(honua["HEIGHT"], [str(size)])
            if crs == "CRS:84":
                self.assertEqual(tuple(map(float, honua["BBOX"][0].split(","))), bbox)
            else:
                self.assertAlmostEqual(float(honua["BBOX"][0].split(",")[-1]), 8399737.89, places=2)

    def test_moving_bboxes_are_unique_and_paired_across_arms(self):
        offsets = [k for repeat in range(1, 5) for clients in (1, 4)
                   for k in wms.moving_offsets(repeat, clients, 32)]
        self.assertEqual(sorted(offsets), list(range(1, 257)))
        for product in wms.PRODUCTS:
            def bboxes(arm, product=product):
                return [parse_qs(urlsplit(wms.route(arm, product, k)).query)["BBOX"][0] for k in offsets]

            honua = bboxes("honua")
            self.assertEqual(len(set(honua)), len(offsets))
            self.assertEqual(honua, bboxes("geoserver"))

    def test_moving_uses_request_number_and_rejects_repeated_base_map(self):
        product = "mercator256"
        fixed = self.png(wms.expected_gray(product))
        new = self.png(wms.expected_gray(product, 2))
        rows = [{"body": body, "phase": phase, "request": index, "error": "", "status": 200}
                for body, phase, index in [(fixed, "warm", 1), (new, "measure", 2), (fixed, "measure", 1)]]
        wms.validate(rows, {"sha256": hashlib.sha256(fixed).hexdigest()}, product, [1, 2])
        self.assertEqual([row["error"] for row in rows], ["", "", "unexpected grayscale values"])

    def test_replay_assigns_window_per_request_and_keeps_fixed_warmup(self):
        def record(conn, route, index, worker, phase, **options):
            return phase, index, route

        with patch.object(wms.replay, "get", side_effect=record):
            rows = wms.replay.block("http://localhost", "/warm", 2, 4, 1,
                                    measured_routes=["/1", "/2", "/3", "/4"])
        self.assertEqual(rows.count(("warm", 1, "/warm")), 2)
        self.assertEqual(sorted(row for row in rows if row[0] == "measure"),
                         [("measure", n, f"/{n}") for n in range(1, 5)])

    def test_expected_ramp_and_rejection_of_wrong_maps(self):
        gray = wms.expected_gray("native256")
        self.assertEqual((gray[0, 0], gray[-1, -1]), (188, 252))
        self.assertEqual(wms.audit_png(self.png(gray), "native256")["max_error"], 0)
        self.assertGreater(wms.audit_png(self.png(gray[::-1]), "native256")["max_error"], 2)
        self.assertRaises(ValueError, wms.audit_png, self.png(gray[:100]), "native256")

    def test_transparent_pixels_disqualify_an_otherwise_correct_ramp(self):
        gray = wms.expected_gray("native256")
        alpha = np.full_like(gray, 255)
        alpha[0, 0] = 0
        row = {"body": self.png(np.dstack((gray, gray, gray, alpha))), "status": 200, "error": ""}
        with patch.object(wms.replay, "block", return_value=[row]), patch.object(Path, "write_bytes"):
            proof = wms.audit(wms.LAYERS, Path("."))["native256"]
        self.assertEqual(proof["verdict"], "Not comparable")
        self.assertEqual(proof["arms"]["honua"]["nonopaque_pixels"], 1)
        self.assertIn("unexpected transparency", proof["reason"])

    def test_control_interpolates_across_wrap_before_grayscale_conversion(self):
        self.assertNotIn("edge_control", wms.PRODUCTS)
        samples = wms.expected_gray("edge_control")[128, 111:116]
        np.testing.assert_allclose(samples, [245, 176, 107, 60, 30], atol=1)

    def test_managed_heap_errors_in_logs_disqualify_responses(self):
        snapshot = {arm: {"container_id": arm} for arm in wms.LAYERS}
        logs = [b"normal", b"java.lang.OutOfMemoryError: Java heap space"]
        with patch.object(wms.subprocess, "check_output", side_effect=logs):
            errors = wms.check_memory_logs(snapshot, "2026-12-13T06:30:00+00:00")
        self.assertEqual(errors, ["geoserver logged a memory failure during replay"])

    def test_wms_heap_does_not_change_wcs_default(self):
        common = {"cpu_nanos": 4_000_000_000, "memory_bytes": 4 * 1024**3,
                  "state": "running", "oom_killed": False, "restarts": 0}
        db = dict(common, image_id="postgis", postgres_options=[])
        snapshot = {"honua": dict(common, settings=wms.replay.HONUA_SETTINGS),
                    "geoserver": dict(common, settings=wms.GS_SETTINGS),
                    "honua-db": db, "geoserver-db": db}
        self.assertIn("-Xmx2g", wms.GS_SETTINGS["EXTRA_JAVA_OPTS"])
        self.assertEqual(wms.replay.resource_errors(snapshot, geoserver_settings=wms.GS_SETTINGS), [])
        self.assertEqual(wms.replay.resource_errors(snapshot), ["unexpected app settings"])
        snapshot["geoserver"]["settings"] = wms.replay.GS_SETTINGS
        self.assertEqual(wms.replay.resource_errors(snapshot), [])

    def test_origin_must_match_inspected_loopback_port(self):
        snapshot = {"honua": {"container_id": "test"}}
        with patch.object(wms.subprocess, "check_output", return_value="127.0.0.1:38681\n") as ports:
            wms.check_origins({"honua": "http://localhost:38681"}, snapshot)
            ports.assert_called_once_with(["docker", "port", "test", "8080/tcp"], text=True)
            for origin in ("http://localhost:38680", "http://example.org:38681", "http://localhost:38681/wms"):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    wms.check_origins({"honua": origin}, snapshot)

    def test_invalid_product_withheld_even_if_both_servers_agree(self):
        row = {"body": self.png(np.full((256, 256), 183)), "status": 200, "error": ""}
        with patch.object(wms.replay, "block", return_value=[row]), patch.object(Path, "write_bytes"):
            proofs = wms.audit(wms.LAYERS, Path("."))
        self.assertTrue(all(p["verdict"] == "Not comparable" for p in proofs.values()))

    def test_timed_body_must_match_verified_digest(self):
        proof = {"sha256": hashlib.sha256(b"verified").hexdigest()}
        rows = [{"body": b, "status": s, "error": ""} for b, s in (
            (b"verified", 200), (b"verified", 503), (b"<ServiceException/>", 200))]
        wms.validate(rows, proof)
        self.assertEqual([row["error"] for row in rows], ["", "HTTP 503", "body differs from verified PNG"])
