import contextlib
import hashlib
import importlib.util
import io
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from raster_source_evidence import verify_source_window

prepare = runpy.run_path(str(SCRIPTS / "prepare-raster-fixture.py"))["prepare"]


discover_coverage = runpy.run_path(str(SCRIPTS / "record-honua-raster-publication.py"))["discover_coverage"]


class RasterPublicationTests(unittest.TestCase):
    @staticmethod
    def responses(available, described):
        def fetch(operation, query):
            if operation == "GetCapabilities":
                assert not query
                tag, ids = "CoverageOfferingBrief", available
            else:
                assert operation == "DescribeCoverage"
                assert query.get("coverage") in available
                tag, ids = "CoverageOffering", described
            rows = "".join(f"<{tag}><name>{key}</name></{tag}>" for key in ids)
            return f'<root xmlns="http://www.opengis.net/wcs">{rows}</root>'

        return fetch

    def test_public_id_is_discovered_and_description_must_match(self):
        self.assertEqual("coverage_0", discover_coverage(self.responses(["coverage_0"], ["coverage_0"])))
        with self.assertRaisesRegex(ValueError, "DescribeCoverage"):
            discover_coverage(self.responses(["coverage_0"], ["coverage_1"]))

    def test_require_unique_coverage_or_explicit_advertised_name(self):
        fetch = self.responses(["coverage_0", "coverage_2"], ["coverage_2"])
        with self.assertRaisesRegex(ValueError, "advertised"):
            discover_coverage(fetch)
        with self.assertRaisesRegex(ValueError, "advertised"):
            discover_coverage(fetch, "coverage_1")
        self.assertEqual("coverage_2", discover_coverage(fetch, "coverage_2"))


class RasterStagingTests(unittest.TestCase):
    def test_resume_reuses_identical_fixture_and_rejects_missing_or_changed_bytes(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temp)
            results = root / "results"
            results.mkdir()
            source = root / "external.tif"
            source.write_bytes(b"fixture")
            prepare(results, source)
            copy = results / "bench_raster.tif"
            self.assertEqual(b"fixture", copy.read_bytes())
            receipt = (results / "raster-source.sha256").read_text()
            self.assertEqual(hashlib.sha256(b"fixture").hexdigest(), receipt.split()[0])
            prepare(results)
            source.write_bytes(b"different input")
            with self.assertRaisesRegex(ValueError, "Supplied GeoTIFF differs"):
                prepare(results, source)
            copy.write_bytes(b"changed output")
            with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
                prepare(results)
            copy.unlink()
            with self.assertRaisesRegex(ValueError, "missing"):
                prepare(results)

    def test_source_hash_with_unavailable_decoder(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"rasterio": None}):
            source = Path(temp) / "raster.tif"
            source.write_bytes(b"source")
            receipt = verify_source_window(source, [], "honua", None)
            self.assertEqual("unavailable", receipt["status"])
            self.assertEqual(hashlib.sha256(b"source").hexdigest(), receipt["source_sha256"])


@unittest.skipUnless(importlib.util.find_spec("rasterio"), "Rasterio required")
class NativeWindowTests(unittest.TestCase):
    def test_endpoints_preserve_query_and_check_samples_mask_and_grid(self):
        import numpy as np
        import rasterio
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin
        from rasterio.windows import Window

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "fixture.tif"
            profile = {"driver": "GTiff", "count": 1, "width": 100, "height": 100, "dtype": "uint16",
                       "transform": from_origin(-50, 25, 0.05, 0.05), "crs": "EPSG:4326", "nodata": 0}
            with rasterio.open(source, "w", **profile) as out:
                values = np.arange(10_000, dtype=np.uint16).reshape(100, 100)
                values[12:20, 12:76] = 0
                out.write(values, 1)

            def fetch(url):
                query = parse_qs(urlsplit(url).query)
                image = "size" in query
                self.assertEqual(["64,64"] if image else ["64"], query["size" if image else "WIDTH"])
                self.assertEqual(["tiff"] if image else ["image/tiff"], query["format" if image else "FORMAT"])
                self.assertEqual(["-49.4,21.2,-46.2,24.4"], query["bbox" if image else "BBOX"])
                if not image:
                    self.assertEqual(["coverage_X"], query["COVERAGE"])
                with rasterio.open(source) as src, MemoryFile() as mem:
                    win = Window(12, 12, 64, 64)
                    nodata = None if "drop_mask" in query else src.nodata
                    with mem.open(**{**profile, "width": 64, "height": 64, "nodata": nodata,
                                     "transform": src.window_transform(win)}) as out:
                        data = src.read(1, window=win)
                        if image:
                            data[10, 10] += 1
                        out.write(data, 1)
                    return 200, "image/tiff", mem.read()

            wcs = {"protocol": "wcs", "url": "http://test/wcs?COVERAGE=coverage_X&WIDTH=256"}
            image = {"protocol": "imageserver", "url": "http://test/ImageServer/exportImage?f=image"}
            verified = verify_source_window(source, [wcs, wcs], "honua", fetch)
            self.assertEqual("verified", verified["status"])
            self.assertEqual(64 * 64 - 512, verified["valid_pixels"])
            self.assertEqual(1, len(verified["endpoints"]))
            mask_only = {**wcs, "url": wcs["url"] + "&drop_mask=1"}
            dropped = verify_source_window(source, [mask_only], "honua", fetch)["endpoints"][0]
            self.assertEqual("mismatch", dropped["status"])
            self.assertEqual(verified["expected"]["sample_sha256"], dropped["observed"]["sample_sha256"])
            self.assertNotEqual(verified["expected"]["mask_sha256"], dropped["observed"]["mask_sha256"])
            output = verify_source_window(source, [wcs, image], "honua", fetch)
            self.assertEqual("unverified", output["status"])
            wcs, image = output["endpoints"]
            self.assertEqual("verified", wcs["status"])
            self.assertEqual("mismatch", image["status"])
            self.assertTrue(image["grid_matches"])
            self.assertEqual(output["expected"]["mask_sha256"], image["observed"]["mask_sha256"])
            self.assertNotEqual(output["expected"]["sample_sha256"], image["observed"]["sample_sha256"])
