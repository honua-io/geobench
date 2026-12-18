import base64
import hashlib
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import point_map_evidence as maps

try:
    import numpy as np
    from PIL import Image, ImageDraw
except ImportError:
    Image = None


def sample_header(index):
    header = {"scenario": "small_map", "iteration": index, "params": {
        "CRS": "CRS:84", "BBOX": "139.64,35.64,139.74,35.74", "WIDTH": "256", "HEIGHT": "256"}}
    return base64.b64encode(json.dumps(header).encode()).decode()


def map_parameters(bounds, projected):
    if projected:
        # Match the forward projection and millimetre precision in raster-helpers.js.
        bounds = [round(6378137 * (math.log(math.tan(math.radians(90 + v) / 2))
                                  if i % 2 else math.radians(v)), 3) for i, v in enumerate(bounds)]
    return {"CRS": "EPSG:3857" if projected else "CRS:84", "WIDTH": "256", "HEIGHT": "256",
            "BBOX": ",".join(map(str, bounds))}


class SampleTests(unittest.TestCase):
    def test_generated_windows_keep_original_pixel_coordinates(self):
        for scenario, bounds in [
            ("medium", (-74.98, 39.75, -69.98, 44.75)),
            # Moving NYC southwest by 0.15625 gives a JS toFixed(4) tie.
            ("medium", (-74.1363, 40.5938, -69.1363, 45.5938)),
            ("medium", (1.35, 47.86, 6.35, 52.86)),
            ("small", (139.6123, 35.6123, 139.7123, 35.7123)),
            ("medium", (-51.63, -28.55, -46.63, -23.55)),
            ("large", (151, -34.08, 180, -4.08)),  # Sydney clipped at 180 degrees
        ]:
            for track in ("wms-getmap", "wms-reprojection"):
                with self.subTest(track=track, bounds=bounds):
                    params = map_parameters(bounds, track == "wms-reprojection")
                    self.assertEqual(maps.sample_parameters(track, scenario, params),
                                     (list(map(float, params["BBOX"].split(","))), params["CRS"], ""))

    def test_wrong_location_jitter_dimensions_and_clipping(self):
        for scenario, bounds in [
            ("medium", (100, 80, 105, 85)),  # correct dimensions but no hotspot
            ("medium", (-74.98, 39.55, -69.98, 44.55)),  # independent axis offsets
            ("medium", (-74.98, 39.7501, -69.98, 44.7501)),  # one grid step off, no tie
            ("medium", (-79.98, 34.75, -74.98, 39.75)),  # diagonal, outside jitter range
            ("medium", (-74.98, 39.75, -69.98, 44.74)),
            ("medium", (-74.98, 39.75, -69.97, 44.75)),
            ("large", (149, -36.08, 180, -6.08)),  # false clipping
            ("large", (151, -34.08, 179, -4.08)),
            ("large", (151, -34.08, 181, -4.08)),
        ]:
            for track in ("wms-getmap", "wms-reprojection"):
                with self.subTest(track=track, bounds=bounds), self.assertRaises(ValueError):
                    maps.sample_parameters(track, scenario, map_parameters(bounds, track == "wms-reprojection"))

    def test_filtered_and_export_windows_use_same_hotspots(self):
        for bbox, valid in [("-74.98,39.75,-69.98,44.75", True), ("100,80,105,85", False)]:
            for track, scenario, params in [
                ("wms-filtered", "equality", {"CRS": "CRS:84", "HEIGHT": "256", "WIDTH": "256",
                                              "CQL_FILTER": "category = 'park'"}),
                ("geoservices-export", "medium", {"BBOXSR": "4326", "IMAGESR": "4326", "SIZE": "256,256"}),
            ]:
                with self.subTest(track=track, bbox=bbox):
                    if valid:
                        maps.sample_parameters(track, scenario, dict(params, BBOX=bbox))
                    else:
                        with self.assertRaises(ValueError):
                            maps.sample_parameters(track, scenario, dict(params, BBOX=bbox))

    @patch.object(maps, "verify_png")
    def test_every_selected_timed_sample_once(self, check):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"

            def replay(indices):
                path.write_text("".join(f'level=info msg="POINT_MAP {sample_header(i)} {"a"*64} AQ=="\n'
                                        for i in indices))
                maps.standard(path, "wms-getmap", {"small": 257})

            replay([1, 2, 0, 256])
            self.assertEqual(check.call_count, 4)
            for invalid in [[], [0, 1, 2], [0, 1, 2, 3], [0, 0, 1, 2, 256], [0, 1, 2, 256, 257]]:
                with self.assertRaises(ValueError):
                    replay(invalid)


@unittest.skipIf(Image is None, "Pixel replay requires NumPy and Pillow")
class SymbolTests(unittest.TestCase):
    @staticmethod
    def png(points):
        image = Image.new("RGBA", (256, 256))
        draw = ImageDraw.Draw(image)
        for x, y in points:
            draw.ellipse((x - 3, y - 3, x + 2, y + 2), fill=(45, 105, 165, 255))
        data = io.BytesIO()
        image.save(data, "PNG")
        return data.getvalue()

    def test_symbols_clipped_at_edge_and_unknown_ink(self):
        x, y = np.array([5, 129, -1]), np.array([125, 222, 0])
        points = [(6, 125), (129, 222), (-1, 0)]
        self.assertTrue(maps.check_pixels(self.png(points), x, y))
        for wrong in [[], points[1:], points + [(83, 152)]]:
            with self.assertRaises(ValueError):
                maps.check_pixels(self.png(wrong), x, y)

    def test_empty_sample_requires_complete_png(self):
        raw = self.png([])
        empty = np.array([], dtype=int)
        self.assertFalse(maps.check_pixels(raw, empty, empty))
        for invalid in (raw[:-1], raw[:-12], raw + b"extra"):
            with self.assertRaisesRegex(ValueError, "incomplete or invalid point map PNG"):
                maps.check_pixels(invalid, empty, empty)

    def test_same_bytes_need_matching_request_and_digest(self):
        raw = self.png([(128, 128)])
        row = {"png": base64.b64encode(raw).decode(), "sha256": hashlib.sha256(raw).hexdigest()}
        cache = {}
        with patch.object(maps, "centers", side_effect=[(np.array([128]), np.array([128])),
                                                       (np.array([20]), np.array([50]))]):
            maps.verify_png(row, [0, 0, 1, 1], "CRS:84", "", cache)
            with self.assertRaises(ValueError):
                maps.verify_png(row, [0, 0, 1, 1], "CRS:84", "category = 'park'", cache)
            with self.assertRaises(ValueError):
                maps.verify_png(dict(row, png="AQ=="), [0, 0, 1, 1], "CRS:84", "", cache)

    def test_predicates_and_north_up_axes(self):
        points = np.array([1.0, 2.0, 3.0])
        data = ({"CRS:84": (points, points)}, np.array([10, 22, 543]), np.array([True, False, False]),
                np.array([15, 30, 47]))
        with patch.object(maps, "fixture", return_value=data):
            for condition, pixel in [("category = 'park'", (64, 192)), ("temperature BETWEEN 25 AND 35", (128, 128)),
                                     ("feature_name LIKE 'feature_54%'", (192, 64))]:
                x, y = maps.centers([0, 0, 4, 4], "CRS:84", condition)
                self.assertEqual(list(zip(x, y)), [pixel])

