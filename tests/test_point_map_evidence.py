import base64
import hashlib
import io
import json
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


class SampleTests(unittest.TestCase):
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

