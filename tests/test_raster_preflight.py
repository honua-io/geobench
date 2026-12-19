import hashlib
import importlib.util
import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import raster_preflight as preflight

AUDIT = runpy.run_path(str(SCRIPTS / "response-shape-audit.py"))
SCENARIOS = {"wcs/large", "cog-export/large"}


class RetentionTests(unittest.TestCase):
    def test_replay_profile_matches_both_capture_routes_in_all_product_order(self):
        env = {"RASTER_WINDOW_MODE": "aligned", "COG_EXPORT_FORMAT": "geotiff",
               "WCS_SCENARIOS": ",".join(preflight.PRODUCTS["wcs"]),
               "COG_EXPORT_SCENARIOS": ",".join(preflight.PRODUCTS["cog-export"])}
        with patch.dict(os.environ, env, clear=True):
            for server in preflight.SERVERS:
                with self.subTest(server=server):
                    config = AUDIT["server_config"](server)
                    actual = [spec for suite in preflight.PRODUCTS for spec in AUDIT["coverage_requests"](config, suite)]
                    expected = [preflight._request(server, f"{suite}/{name}", "coverage_0")
                                for suite, names in preflight.PRODUCTS.items() for name in names]
                    self.assertEqual(11, len(actual))
                    self.assertEqual(expected, actual)

    def test_refuses_writable_shared_retention_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "raster-preflight"
            root.mkdir()
            root.chmod(0o777)
            with self.assertRaisesRegex(ValueError, "unsafe retention directory"):
                preflight.retain(Path(temp), {"server": "honua"}, [], {})

    def test_bounded_transport_disallows_redirects_and_oversized_bodies(self):
        response = MagicMock()
        response.read.return_value = b"x" * (preflight.MAX_TIFF_BYTES + 1)
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(ValueError, "oversized"):
                AUDIT["http_get"]("http://localhost:8081/example", retained=True)
            response.read.assert_called_once_with(preflight.MAX_TIFF_BYTES + 1)
            self.assertIsNone(opener.call_args.args[0]().redirect_request(None, None, 301, None, None, None))

    def test_no_error_body_or_existing_arm_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            receipt = {"server": "geoserver", "raster_source": {"endpoints": []}}
            preflight.retain(directory, receipt, [({"status": 500}, b"private error page")], {})
            root = directory / "raster-preflight"
            self.assertEqual([], list((root / "geoserver").iterdir()))
            with self.assertRaises(FileExistsError):
                preflight.retain(directory, receipt, [], {})
            (root / "honua").symlink_to(root / "geoserver", target_is_directory=True)
            with self.assertRaises(FileExistsError):
                preflight.retain(directory, {**receipt, "server": "honua"}, [], {})


@unittest.skipUnless(importlib.util.find_spec("rasterio"), "optional Rasterio decoder")
class RasterPreflightTests(unittest.TestCase):
    def setUp(self):
        import numpy as np
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin

        def tiff(values, transform):
            with MemoryFile() as mem:
                with mem.open(driver="GTiff", width=values.shape[1], height=values.shape[0], count=1, dtype="uint16",
                              nodata=0, crs="EPSG:4326", transform=transform) as ds:
                    ds.write(values, 1)
                return mem.read()

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.root = self.directory / "raster-preflight"
        raw = np.indices((600, 600)).sum(axis=0) + 1
        centers = (2 * np.arange(256) + 1) * 600 // 512
        skipped = centers // 2 * 2
        grid = from_origin(-61.1, 31.1, 30 / 256, 30 / 256)
        shifted = from_origin(-61.15, 31.15, 30 / 256, 30 / 256)
        self.good = tiff(raw[np.ix_(centers, centers)], grid)
        self.bad = tiff(raw[np.ix_(skipped, skipped)], shifted)
        self.shifted_only = tiff(raw[np.ix_(centers, centers)], shifted)
        start = (600 - 64) // 3
        crop = from_origin(-61.1 + start * 0.05, 31.1 - start * 0.05, 0.05, 0.05)
        self.control = tiff(raw[start:start + 64, start:start + 64], crop)
        self.source = self.directory / "bench_raster.tif"
        self.source.write_bytes(tiff(raw, from_origin(-61.1, 31.1, 0.05, 0.05)))
        self.pin = hashlib.sha256(self.source.read_bytes()).hexdigest()
        (self.directory / "raster-source.sha256").write_text(f"{self.pin}  bench_raster.tif\n")
        (self.directory / "honua-raster-publication.json").write_text(json.dumps({
            "source_sha256": self.pin, "service": "default", "display_tiles": 0, "raster_id": 1,
            "storage_layer_id": 1, "wcs_path": "/ogc/services/default/wcs", "wcs_coverage": "coverage_0",
        }))

    def capture(self, server, wcs, export, *, retain=True):
        output = self.directory / f"{server}-response-shapes.json"
        env = {"GEOBENCH_RASTER_PATH": str(self.source), "RASTER_WINDOW_MODE": "aligned",
               "WCS_SCENARIOS": "large", "COG_EXPORT_SCENARIOS": "large", "COG_EXPORT_FORMAT": "geotiff"}
        if retain:
            env["GEOBENCH_RETAIN_RASTER_PREFLIGHT"] = "1"
        args = ["audit", "--server", server, "--tests", "wcs", "cog-export", "--output", str(output)]
        replies = [wcs, export, self.control] + ([self.control] if server == "honua" else [])
        get = Mock(side_effect=[(200, "image/tiff", body) for body in replies])
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", args), \
                patch.dict(AUDIT["main"].__globals__, http_get=get):
            self.assertEqual(0, AUDIT["main"]())
        self.assertEqual(len(replies), get.call_count)
        for call in get.call_args_list:
            self.assertEqual({"retained": True} if retain else {}, call.kwargs)
        return output

    def pair(self):
        self.capture("honua", self.good, self.good)
        return self.capture("geoserver", self.bad, self.bad)

    def verify(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("must replay offline")):
            return preflight.verify(self.directory, SCENARIOS, self.pin)

    def test_retention_is_opt_in_and_replays_each_actual_response(self):
        self.capture("honua", self.good, self.good, retain=False)
        self.assertFalse(self.root.exists())
        self.capture("honua", self.good, self.bad)
        self.capture("geoserver", self.bad, self.good)
        self.assertEqual({"wcs/large": ["geoserver"], "cog-export/large": ["honua"]}, self.verify())
        files = list(self.root.glob("*/*.tif"))
        self.assertEqual(7, len(files))
        for path in files:
            self.assertEqual(0, path.stat().st_mode & 0o077)

    def test_rejects_substituted_bodies_even_with_new_wire_digest(self):
        output = self.pair()
        self.assertEqual({s: ["geoserver"] for s in SCENARIOS}, self.verify())
        (self.root / "geoserver" / "wcs-large.tif").write_bytes(self.good)
        receipt = json.loads(output.read_text())
        receipt["entries"][0].update(bytes=len(self.good), sha256=hashlib.sha256(self.good).hexdigest())
        output.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "geoserver wcs/large"):
            self.verify()

    def test_missing_symlinked_or_wrong_controls_on_either_arm_are_rejected(self):
        self.pair()
        for server, protocol in (("honua", "imageserver"), ("honua", "wcs"), ("geoserver", "wcs")):
            with self.subTest(server=server, protocol=protocol):
                path = self.root / server / f"native-{protocol}.tif"
                path.unlink()
                with self.assertRaises(ValueError):
                    self.verify()
                path.symlink_to(self.source)
                with self.assertRaises(ValueError):
                    self.verify()
                path.unlink()
                path.write_bytes(self.good)
                with self.assertRaises(ValueError):
                    self.verify()
                path.write_bytes(self.control)

    def test_rejects_forged_request_grid_band_difference_or_native_receipt(self):
        output = self.pair()
        original = output.read_text()
        for field, change in (
            ("route", lambda item: item["entries"][0].update(url=item["entries"][0]["url"] + "&SCALEFACTOR=1")),
            ("window", lambda item: item["raster_source"]["aligned_windows"]["large"].update(column=1)),
            ("mask", lambda item: item["entries"][0]["decoded_pixels"]["bands"][0].update(mask_sha256="0" * 64)),
            ("diagnosis", lambda item: item["entries"][0]["source_difference"].update(different_samples=1)),
            ("control", lambda item: item["raster_source"]["endpoints"][0].update(sha256="f" * 64)),
        ):
            with self.subTest(field=field):
                item = json.loads(original)
                change(item)
                output.write_text(json.dumps(item))
                with self.assertRaises(ValueError):
                    self.verify()
        output.write_text('{"server": "other",' + original[1:])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.verify()

    def test_source_publication_and_exact_artifact_set_required(self):
        self.pair()
        extra = self.root / "honua" / "unused.tif"
        extra.write_bytes(self.bad)
        with self.assertRaisesRegex(ValueError, "unexpected"):
            self.verify()
        extra.unlink()
        publication = self.directory / "honua-raster-publication.json"
        original = publication.read_text()
        publication.write_text(original.replace("coverage_0", "coverage_1"))
        with self.assertRaises(ValueError):
            self.verify()
        publication.write_text(original)
        self.source.write_bytes(self.good)
        with self.assertRaisesRegex(ValueError, "source digest"):
            self.verify()

    def test_grid_only_failure_is_not_a_pixel_exclusion(self):
        self.capture("honua", self.good, self.shifted_only)
        self.capture("geoserver", self.bad, self.bad)
        with self.assertRaisesRegex(ValueError, "grid-only"):
            self.verify()
