import argparse
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

DRIVER = Path(__file__).resolve().parents[1] / "scripts/honua-performance/follow-up/mixed-http"
sys.path.insert(0, str(DRIVER))
import oracles
import replay
import workload

sys.path.remove(str(DRIVER))


def varint(num):
    out = bytearray()
    while num > 127:
        out.append((num & 127) | 128)
        num >>= 7
    out.append(num)
    return bytes(out)


def message(field_number, data):
    return varint(field_number * 8 + 2) + varint(len(data)) + data


def pbf(coordinates, count):
    geometry = message(3, coordinates)
    row = message(15, message(1, b"a") + message(2, geometry))
    content = message(13, message(1, b"feature_name")) + row * count
    return message(2, message(1, content))


def png(values):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    scanlines = (b"\0" + values) * 128
    header = struct.pack(">IIBBBBB", 128, 128, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))


class MixedReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((DRIVER / "fixture.json").read_text())
        cls.cases, cls.ref = workload.build(cls.fixture)

    def test_schedule_is_counterbalanced_across_arms(self):
        first = replay.schedule(self.cases, 3, 1)
        self.assertEqual(first, replay.schedule(self.cases, 3, 1))
        self.assertNotEqual(first, replay.schedule(self.cases, 3, 2))
        self.assertNotIn(self.ref, first)
        for start in range(0, len(first), 14):
            cycle = first[start:start + 14]
            self.assertEqual(set(cycle), set(self.cases))
            self.assertEqual(sum(c.eligible for c in cycle), 10)

    def test_fixture_selects_native_and_encoded_collections(self):
        by_name = {case.name: case.path for case in self.cases}
        for case in ("native_item", "native_conditional"):
            self.assertIn(f"/collections/{self.fixture['native_collection']}/items/", by_name[case])
        self.assertIn(f"/collections/{self.fixture['point_collection']}/items/", by_name["control_item_gml"])
        self.assertIn(f"/collections/{self.fixture['encoded_polygon_collection']}/items?", by_name["complex_page"])

    def test_explicit_xy_stride_and_feature_count(self):
        self.assertEqual(oracles.check_pbf(pbf(b"\x80\x01\x00", 128), self.fixture)["points"], 128)
        with self.assertRaisesRegex(ValueError, "ordinates"):
            oracles.check_pbf(pbf(b"\x01\x02\x03", 128), self.fixture)
        with self.assertRaisesRegex(ValueError, "128 PBF features"):
            oracles.check_pbf(pbf(b"\x01\x02", 127), self.fixture)

    def test_multiple_colors_in_map(self):
        self.assertEqual(oracles.check_png(png(bytes(range(128))))["colors"], 128)
        with self.assertRaisesRegex(ValueError, "blank"):
            oracles.check_png(png(bytes(128)))

    def test_generation_timestamp_is_the_only_json_exclusion(self):
        page = next(c for c in self.cases if c.name == "complex_page")
        first = b'{"timeStamp": "today","prop":1}'
        second = b'{"timeStamp":"tomorrow","prop":1}'
        self.assertEqual(oracles.wire_digest(page, first), oracles.wire_digest(page, second))
        self.assertNotEqual(oracles.wire_digest(page, first), oracles.wire_digest(page, second.replace(b"1", b"2")))

    def test_raster_band_values_validated(self):
        case = next(c for c in self.cases if c.name == "raster_identify")
        body = {"properties": {"HasData": True, "BandCount": 2, "Band_1": 31, "Band_2": 22}}
        _, shape = oracles.inspect(case, json.dumps(body).encode(), self.fixture)
        self.assertEqual(shape, {"bands": [31, 22]})
        body["properties"]["Band_2"] = None
        with self.assertRaisesRegex(ValueError, "wrong identify values"):
            oracles.inspect(case, json.dumps(body).encode(), self.fixture)

    def test_wms_xml_exception_is_preserved_and_other_requests_finish(self):
        cases = {c.name: {"path": c.path, "status": 200, "mime": "image/png", "wire_sha256": oracles.digest(b"png")}
                 for c in self.cases}
        oracle = {"cases": cases, "errors": [], "etag": "test", "fixture_sha256": oracles.digest(oracles.canonical(self.fixture))}

        def replies(conn, case, tag):
            if case.name == "wms_nearest":
                return 200, "application/xml", None, b"<ServiceException/>"
            return 200, "image/png", "test", b"png"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            replay.save(root / "oracle.json", oracle)
            args = argparse.Namespace(fixture=DRIVER / "fixture.json", oracle=root / "oracle.json", clients=1,
                                      cycles=1, warmup=1, pair=1, arm="baseline", base="http://localhost", output=root / "out.json")
            with (
                patch.object(replay, "connect", return_value=Mock()),
                patch.object(replay, "request", replies),
                self.assertRaises(SystemExit) as failure,
            ):
                replay.run(args)
            self.assertEqual(failure.exception.code, 3)
            run = replay.load(args.output)
            self.assertEqual(len(run["samples"]), len(self.cases))
            self.assertEqual([s["case"] for s in run["warmup_failures"]], ["wms_nearest"])
            errors = [s for s in run["samples"] if "error" in s]
            self.assertEqual([(s["case"], s["mime"], s["error_body"]) for s in errors],
                             [("wms_nearest", "application/xml", "<ServiceException/>")])

    def test_timeout_is_counted_and_latency_is_nearest_rank(self):
        rows = [{"latency_us": n} for n in range(1, 101)]
        rows[-1]["error"] = "timeout"
        self.assertEqual(replay.block_metrics(rows, 2),
                         {"attempts": 100, "errors": 1, "attempts_per_s": 50, "ok_per_s": 49.5, "p95_ms": .095, "ok_p95_ms": .095})

        self.assertIsNone(replay.block_metrics([rows[-1]], 2)["ok_p95_ms"])


if __name__ == "__main__":
    unittest.main()
