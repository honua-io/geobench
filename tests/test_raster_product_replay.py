"""Offline checks for the finite-count paired public raster comparison."""

import hashlib
import importlib
import os
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
replay = importlib.import_module("replay-raster-products")
audit = importlib.import_module("response-shape-audit")
source = importlib.import_module("raster_source_evidence")


class RasterProductReplayTests(unittest.TestCase):
    def test_balanced_adjacent_pair_crossovers(self):
        schedule = list(replay.order(4))
        self.assertEqual(len(schedule), 4 * 2 * len(replay.PRODUCTS) * 2)
        first = Counter()
        for left, right in zip(schedule[::2], schedule[1::2], strict=True):
            self.assertEqual(left[:3], right[:3])
            self.assertEqual({left[3], right[3]}, set(replay.ARMS))
            first[left[1:]] += 1
        self.assertEqual(set(first.values()), {2})
        self.assertEqual(len(first), 2 * len(replay.PRODUCTS) * 2)

    def test_explicit_nearest_in_live_and_native_control_urls(self):
        with patch.dict(os.environ, {"RASTER_WINDOW_MODE": "aligned", "WCS_SCENARIOS": "medium,native256",
                                    "COG_EXPORT_SCENARIOS": "hd512,native256", "COG_EXPORT_FORMAT": "tiff"}):
            for arm in replay.ARMS:
                server = audit.ServerConfig(arm, "http://fixture")
                for suite in ("wcs", "cog-export"):
                    for entry in audit.coverage_requests(server, suite, explicit_nearest=True):
                        probe = source.aligned_request_url(entry, "-61.1,27.9,-57.9,31.1", 64, arm)
                        for uri in (entry["url"], probe):
                            args = parse_qs(urlsplit(uri).query)
                            if entry["protocol"] == "imageserver":
                                self.assertEqual(args["interpolation"], ["RSP_NearestNeighbor"])
                            else:
                                expected = ("nearest neighbor" if arm == "honua" else
                                            "http://www.opengis.net/def/interpolation/OGC/1/nearest-neighbor")
                                self.assertEqual(args["INTERPOLATION"], [expected])

    def test_error_status_bad_payload_and_header_timestamp(self):
        body = b"verified"
        rows = []
        for i, (status, payload) in enumerate(((200, body), (503, b"<error/>"), (200, b"truncated"))):
            conn = Mock()
            conn.getresponse.return_value.status = status
            conn.getresponse.return_value.read.return_value = payload
            with patch.object(replay, "perf_counter_ns", side_effect=(i * 1000, i * 1000 + 100, i * 1000 + 300)):
                rows.append(replay.get(conn, "/product", i + 1, 0, "measure"))
        replay.validate(rows, {"sha256": hashlib.sha256(body).hexdigest(), "dimensions": {"width": 256, "height": 256}})
        metrics = replay.block_metrics(rows)
        self.assertEqual((metrics["attempted"], metrics["passed"]), (3, 1))
        self.assertEqual(metrics["passed_s"], 1 / 0.0000023)
        self.assertEqual(metrics["headers_p95_ms"], 0.0001)
        self.assertEqual(metrics["p95_ms"], 0.0003)
        self.assertEqual(metrics["errors"], {"HTTP 503": 1, "product differs from verified response": 1})
        self.assertEqual([row["bytes"] for row in rows], [8, 8, 9])
        self.assertTrue(all("body" not in row for row in rows))

    def test_summary_keeps_failed_arm_counts_and_withholds_its_comparison(self):
        blocks = [{"repeat": r, "clients": c, "product": p, "arm": a, "attempted": 32, "passed": 32,
                   "warm_attempted": c * 2, "warm_passed": c * 2, "p95_ms": 2.0 if a == "honua" else 8.0,
                   "headers_p95_ms": 1, "passed_s": 10 if a == "honua" else 2}
                  for r, c, p, a in replay.order(2)]
        blocks[0]["passed"] = 29
        cells = replay.summarize(blocks, {p: {"verdict": "Comparable"} for p in replay.PRODUCTS}, [], 2, 32)
        failed = [c for c in cells if not c["qualified"]]
        self.assertEqual(len(failed), 1)
        cell = failed[0]
        self.assertEqual((cell["arms"]["honua"]["attempted"], cell["arms"]["honua"]["passed"]), (64, 61))
        self.assertEqual((cell["arms"]["geoserver"]["attempted"], cell["arms"]["geoserver"]["passed"]), (64, 64))
        self.assertNotIn("paired_honua_over_geoserver_p95_ms", cell)
        self.assertTrue(all(c["paired_honua_over_geoserver_p95_ms"] == [0.25, 0.25] for c in cells if c["qualified"]))

    def test_first_body_byte_observation_preserves_payload_and_handles_empty_response(self):
        conn = Mock()
        response = conn.getresponse.return_value
        response.status, response.length = 200, 4
        response.peek.return_value = response.read.return_value = b"tiff"
        with patch.object(replay, "perf_counter_ns", side_effect=(10, 30, 40, 80)):
            row = replay.get(conn, "/tile", 1, 0, "measure", first_body_byte=True)
        self.assertEqual((row["headers_ns"], row["first_body_byte_ns"], row["total_ns"]), (20, 30, 70))
        self.assertEqual(row["body"], b"tiff")
        response.peek.reset_mock()
        response.length, response.read.return_value = 0, b""
        with patch.object(replay, "perf_counter_ns", side_effect=(10, 30, 35)):
            row = replay.get(conn, "/tile", 2, 0, "measure", first_body_byte=True)
        self.assertIsNone(row["first_body_byte_ns"])
        response.peek.assert_not_called()
