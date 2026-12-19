import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SHAPES = runpy.run_path(str(SCRIPTS / "response-shape-audit.py"))
AUDIT = runpy.run_path(str(SCRIPTS / "audit-fairness.py"))
REPORT = runpy.run_path(str(SCRIPTS / "generate-report.py"))


class StandardShapeTests(unittest.TestCase):
    @staticmethod
    def feature(identifier, **extra):
        return {"attributes": {"id": identifier, **extra}, "geometry": {"x": 1.5, "y": 2.25}}

    @staticmethod
    def sample(*rows, key="features"):
        shape = SHAPES["geoservices_feature_shape"]({key: list(rows)})
        return dict(shape, family="feature", status=200)

    def test_aliases_are_verified_on_every_row_before_comparing_unordered_results(self):
        honua = self.sample(self.feature(1), self.feature(2))
        for key, attr in (("features", "objectid"), ("results", "synthetic_id")):
            with self.subTest(attr=attr):
                def alias(i, attr=attr):
                    return {attr: i if attr == "objectid" else f"bench_points.{i}"}
                geoserver = self.sample(self.feature(2, **alias(2)), self.feature(1, **alias(1)), key=key)
                self.assertEqual(geoserver["verified_identity_aliases"], [attr])
                self.assertEqual(AUDIT["compare_shape_group"]([honua, geoserver])[0], "Comparable")
                self.assertIn("verified identity aliases", REPORT["compare_shape_group"]([honua, geoserver])[1])
                mismatched = self.sample(self.feature(2, **alias(2)), self.feature(1, **alias(7)), key=key)
                self.assertEqual(mismatched["verified_identity_aliases"], [])
                self.assertEqual(AUDIT["compare_shape_group"]([honua, mismatched])[0], "Not comparable")

    def test_changes_to_any_point_attribute_or_coordinate_are_rejected(self):
        original = self.sample(self.feature(1), self.feature(2, name="original"))
        moved = self.feature(2, name="original")
        moved["geometry"]["x"] += 1
        for second in (self.feature(2, name="other"), moved, self.feature(1)):
            changed = self.sample(self.feature(1), second)
            for comparator in (AUDIT, REPORT):
                self.assertEqual(comparator["compare_shape_group"]([original, changed])[0], "Not comparable")

    @patch.dict(os.environ, {}, clear=True)
    def test_wmts_shape_uses_published_layer_style_and_tile_matrix(self):
        for server, layer, style, matrix in [
            ("honua", "default:bench_points", "default", "0"),
            ("geoserver", "geobench:bench_points", "", "EPSG:900913:0"),
        ]:
            config = SHAPES["ServerConfig"](server, "http://example.test")
            requests = SHAPES["wmts_requests"](config)
            self.assertEqual([row["request"] for row in requests], ["z0", "z1", "z2"])
            for level, (request, col, row) in enumerate(zip(requests, "010", "001", strict=True)):
                params = parse_qs(urlsplit(request["url"]).query, keep_blank_values=True)
                self.assertEqual(params["LAYER"], [layer])
                self.assertEqual(params["STYLE"], [style])
                self.assertEqual(params["TILEMATRIX"], [matrix[:-1] + str(level)])
                self.assertEqual(params["TILECOL"], [col])
                self.assertEqual(params["TILEROW"], [row])
                self.assertEqual(params["FORMAT"], ["image/png"])
            with patch.dict(os.environ, WMTS_SCENARIOS="z1"):
                self.assertEqual(SHAPES["wmts_requests"](config), requests[1:2])
