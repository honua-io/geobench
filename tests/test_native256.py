"""The repeated native crop must be identical in both load and off-load requests."""

import copy
import importlib.util
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from raster_evidence import decoded_raster_pixels
from raster_source_evidence import (
    NATIVE256_BBOX,
    SOURCE_CELLS,
    aligned_bbox,
    aligned_source,
    audited_shape_entries,
    compare_raster_evidence,
    matches_aligned_request,
    output_size,
    verify_source_window,
)
from wcs_request import coverage_url

AUDIT = runpy.run_path(str(ROOT / "scripts/response-shape-audit.py"))
REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))


class Native256RequestTests(unittest.TestCase):
    def test_load_and_shape_requests_match_in_both_products_and_warmup(self):
        js = r"""
import fs from 'node:fs';
import vm from 'node:vm';
function load(name, ctx) {
  const src = fs.readFileSync('src/tests/' + name + '.js', 'utf8')
    .replace(/^import[\s\S]*?;\s*/gm, '').replace(/export (var|function|const) /g, '$1 ');
  vm.runInContext(src, ctx);
}
const rows = [];
for (const server of ['geoserver', 'honua']) {
  for (const suite of ['wcs', 'cog-export']) {
    for (const selected of ["default", "native", "aligned"]) {
      const env = { SERVER: server, COG_EXPORT_FORMAT: 'tiff' };
      const which = suite === 'wcs' ? 'WCS_SCENARIOS' : 'COG_EXPORT_SCENARIOS';
      if (selected === 'native') env[which] = 'native256';
      if (selected === 'aligned') {
        env.RASTER_WINDOW_MODE = 'aligned';
        env[which] = suite === 'wcs' ? 'small,medium,large,native256,source16,source384' : 'small,medium,large,hd512,native256';
      }
      const helpers = vm.createContext({__ENV: env});
      load('raster-helpers', helpers);
      const wms = vm.createContext({__ENV: env});
      load('wms-helpers', wms);
      const urls = [];
      const capture = new Error('request captured');
      const ctx = vm.createContext({ __ENV: env, __ITER: 0, __VU: 1, Rate: function(){}, Trend: function(){},
        http: {get(url) { urls.push(url); throw capture; }}, rasterThresholds: () => ({}), recordOutcome: () => {}, startRequest: params => params,
        durationToSeconds: () => 5, buildWcsGetCoverageRequest: wms.buildWcsGetCoverageRequest,
        coverageBbox: helpers.coverageBbox, NATIVE256_BBOX: helpers.NATIVE256_BBOX });
      load('raster-schedule', ctx);
      load(suite, ctx);
      const scenarios = Object.values(ctx.options.scenarios).filter(s => s.tags.bbox_size);
      if (selected !== 'default') for (const exec of [Object.values(ctx.options.scenarios)[0].exec, ...scenarios.flatMap(s => [s.exec, s.exec])]) {
        try { ctx[exec](); } catch (e) { if (e !== capture) throw e; }
      }
      rows.push({ server, suite, selected, ids: scenarios.map(s => s.tags.bbox_size), urls });
    }
  }
}
console.log(JSON.stringify(rows));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], cwd=ROOT,
                              capture_output=True, text=True, check=True)
        for row in json.loads(proc.stdout):
            suite = row["suite"]
            name = row["server"]
            with self.subTest(suite=suite, product=name, selected=row["selected"]):
                env = {"COG_EXPORT_FORMAT": "tiff"}
                selected = row["selected"]
                if selected != "default":
                    env["WCS_SCENARIOS" if suite == "wcs" else "COG_EXPORT_SCENARIOS"] = ",".join(row["ids"])
                if selected == "aligned":
                    env["RASTER_WINDOW_MODE"] = "aligned"
                with patch.dict(os.environ, env, clear=True):
                    config = AUDIT["ServerConfig"](name, f"http://{name}:8080")
                    specs = AUDIT["coverage_requests"](config, suite)
                self.assertEqual(row["ids"], [r["request"] for r in specs])
                lines = []
                metrics = {name: {suite: {scenario: {"rps": 10} for scenario in row["ids"]}}}
                REPORT["add_scenario_section"](lines, metrics, [name], suite, suite, "Window")
                self.assertEqual("native256 (repeated fixed window)" in "\n".join(lines), selected != "default")
                self.assertEqual("source16 (0.8° window)" in "\n".join(lines), suite == "wcs" and selected == "aligned")
                if selected == "default":
                    self.assertEqual(row["ids"], ["small", "medium", "large"] + (["hd512"] if suite == "cog-export" else []))
                    continue
                expected = ["native256"] if selected == "native" else (
                    ["small", "medium", "large"] + (["hd512"] if suite == "cog-export" else []) + ["native256"]
                    + (["source16", "source384"] if suite == "wcs" else []))
                self.assertEqual(row["ids"], expected)
                # The first warmup selects the first product. Its measured requests repeat the same window.
                self.assertEqual(row["urls"][0], row["urls"][1])
                self.assertEqual(len(row["urls"]), 1 + 2 * len(specs))
                for idx, spec in enumerate(specs):
                    first, second = row["urls"][1 + 2 * idx:3 + 2 * idx]
                    self.assertEqual(first, second)
                    load_url, audit_url = urlsplit(first), urlsplit(spec["url"])
                    self.assertEqual((load_url.netloc, load_url.path), (audit_url.netloc, audit_url.path))
                    self.assertEqual(parse_qs(load_url.query), parse_qs(audit_url.query))
                    if name == "geoserver" and spec["request"] == "small":
                        query = parse_qs(load_url.query)
                        self.assertEqual(query["SCALEFACTOR"], ["128"])
                        self.assertNotIn("SCALESIZE", query)
                        self.assertFalse(matches_aligned_request(
                            {**spec, "url": spec["url"] + "&SCALESIZE=i(256),j(256)"}, "small"))
                        self.assertFalse(matches_aligned_request(
                            {**spec, "url": spec["url"].replace("SCALEFACTOR=128", "SCALEFACTOR=127")}, "small"))
                    self.assertTrue(matches_aligned_request(spec, spec["request"]))
                    self.assertEqual(spec["window_mode"], "aligned" if selected == "aligned" else "moving")
                    size = output_size(spec["request"])
                    self.assertEqual(spec["expected_dimensions"], {"width": size, "height": size})
                scenario, = [s for s in REPORT["TEST_DEFINITIONS"][suite]["scenarios"] if s["id"] == "native256"]
                self.assertEqual(scenario["tag_value"], "native256")
                self.assertIn("repeated fixed window", scenario["label"])


@unittest.skipUnless(importlib.util.find_spec("rasterio"), "Rasterio required")
class Native256SourceTests(unittest.TestCase):
    def test_export_and_coverage_share_geoserver_comparator_with_distinct_honua_endpoints(self):
        env = {"RASTER_WINDOW_MODE": "aligned", "COG_EXPORT_FORMAT": "tiff",
               "WCS_SCENARIOS": "small,medium,large,native256",
               "COG_EXPORT_SCENARIOS": "small,medium,large,native256"}
        with patch.dict(os.environ, env, clear=True):
            for server in ("honua", "geoserver"):
                config = AUDIT["ServerConfig"](server, "http://example")
                wcs, exports = (AUDIT["coverage_requests"](config, suite) for suite in ("wcs", "cog-export"))
                self.assertEqual(len(wcs), 4)
                for coverage, export in zip(wcs, exports, strict=True):
                    self.assertEqual(coverage["request"], export["request"])
                    self.assertEqual(coverage["protocol"], "wcs")
                    if server == "geoserver":
                        self.assertEqual(coverage["url"], export["url"])
                    else:
                        self.assertEqual(export["protocol"], "imageserver")
                        self.assertNotEqual(urlsplit(coverage["url"]).path, urlsplit(export["url"]).path)

    def test_actual_crop_samples_mask_and_grid_gate_equal_outputs(self):
        import numpy as np
        import rasterio
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin
        from rasterio.windows import from_bounds

        spec = {"family": "raster", "request": "native256", "suite": "wcs",
                "protocol": "wcs",
                "url": coverage_url("http://test/wcs", "honua", "coverage_X", NATIVE256_BBOX, 256, 256, "image/tiff")}
        dimensions = {"width": 256, "height": 256}
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "fixture.tif"
            profile = {"driver": "GTiff", "count": 1, "width": 264, "height": 264, "dtype": "uint16",
                       "transform": from_origin(-61.2, 31.3, 0.05, 0.05), "crs": "EPSG:4326", "nodata": 0}
            values = np.arange(264 * 264, dtype=np.uint16).reshape(264, 264)
            values[19:21, :] = 0
            with rasterio.open(source, "w", **profile) as dst:
                dst.write(values, 1)

            def fetch(url):
                params = parse_qs(urlsplit(url).query)
                bounds = tuple(map(float, params["BBOX"][0].split(",")))
                with rasterio.open(source) as src, MemoryFile() as mem:
                    win = from_bounds(*bounds, transform=src.transform).round_offsets().round_lengths()
                    with mem.open(**{**profile, "width": win.width, "height": win.height,
                                     "transform": src.window_transform(win)}) as dst:
                        dst.write(src.read(1, window=win), 1)
                    return 200, "image/tiff", mem.read()

            receipt = verify_source_window(source, [spec], "honua", fetch)
            crop = receipt["native256"]
            self.assertEqual((crop["status"], crop["column"], crop["row"]), ("aligned", 2, 4))
            self.assertLess(crop["valid_pixels"], 256 ** 2)
            body = fetch("http://test/wcs?BBOX=" + NATIVE256_BBOX)[2]
            sample = {**spec, "dimensions": dimensions, "raster_header_valid": True, "image_format": "tiff",
                      "decoded_pixels": decoded_raster_pixels(body, dimensions, "tiff")}
            entry, = audited_shape_entries({"raster_source": receipt, "entries": [sample]}, "honua")
            self.assertEqual(compare_raster_evidence([entry, entry])[0], "Comparable")
            for field in ("sample_sha256", "mask_sha256", "transform"):
                altered = copy.deepcopy(entry)
                if field == "transform":
                    altered["decoded_pixels"]["transform"][0] += 0.05
                else:
                    altered["decoded_pixels"]["bands"][0][field] = "0" * 64
                self.assertEqual(compare_raster_evidence([altered, altered])[0], "Not comparable")
            self.assertEqual(compare_raster_evidence([{**entry, "native256_source": {}}])[0], "Partial")
            wrong_url = {**sample, "url": sample["url"].replace("-61.1", "-61.11")}
            altered, = audited_shape_entries({"raster_source": receipt, "entries": [wrong_url]}, "honua")
            self.assertEqual(compare_raster_evidence([altered, altered])[0], "Not comparable")
            # A different native pixel size still covers the fixed bounds, but would need resampling.
            with rasterio.open(source, "r+") as dst:
                dst.transform = from_origin(-61.2, 31.3, 0.1, 0.1)
            wrong_grid = verify_source_window(source, [spec], "honua", fetch)["native256"]
            self.assertEqual(wrong_grid["status"], "unaligned")
            self.assertEqual(compare_raster_evidence([{**entry, "native256_source": wrong_grid}])[0], "Not comparable")

    def test_fixed_nearest_references_match_rescaled_native_pixels_and_fail_closed(self):
        import numpy as np
        import rasterio
        from affine import Affine
        from rasterio.enums import Resampling
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin

        env = {"RASTER_WINDOW_MODE": "aligned", "COG_EXPORT_FORMAT": "tiff",
               "WCS_SCENARIOS": "small,medium,large,native256,source16,source384",
               "COG_EXPORT_SCENARIOS": "small,medium,large,hd512,native256"}
        with patch.dict(os.environ, env, clear=True):
            config = AUDIT["ServerConfig"]("honua", "http://test")
            specs = AUDIT["coverage_requests"](config, "wcs") + AUDIT["coverage_requests"](config, "cog-export")
        profile = {"driver": "GTiff", "count": 1, "width": 612, "height": 612, "dtype": "uint16",
                       "transform": from_origin(-61.2, 31.3, 0.05, 0.05), "crs": "EPSG:4326", "nodata": 0}
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "fixture.tif"
            values = np.arange(612**2, dtype=np.uint32).reshape(612, 612) % 1377 + 1
            values[4::13, 2::7] = 0
            with rasterio.open(source, "w", **profile) as dst:
                dst.write(values.astype("uint16"), 1)

            def fetch(url):
                params = {key.lower(): values for key, values in parse_qs(urlsplit(url).query).items()}
                bounds = tuple(map(float, params["bbox"][0].split(",")))
                if "size" in params:
                    width, height = map(int, params["size"][0].split(","))
                else:
                    width, height = int(params["width"][0]), int(params["height"][0])
                with rasterio.open(source) as src, MemoryFile() as mem:
                    win = src.window(*bounds).round_offsets().round_lengths()
                    output_grid = src.window_transform(win) * Affine.scale(win.width / width, win.height / height)
                    with mem.open(**{**profile, "width": width, "height": height, "transform": output_grid}) as dst:
                        dst.write(src.read(1, window=win, out_shape=(height, width), resampling=Resampling.nearest), 1)
                    return 200, "image/tiff", mem.read()

            receipt = verify_source_window(source, specs, "honua", fetch)
            self.assertEqual(receipt["status"], "verified")
            self.assertEqual(set(receipt["aligned_windows"]), set(SOURCE_CELLS))
            for spec in specs:
                name = spec["request"]
                with self.subTest(suite=spec["suite"], name=name):
                    product = AUDIT["summarize_entry"]({**spec, "status": 200, "content_type": "image/tiff"},
                                                       fetch(spec["url"])[2], None)
                    self.assertEqual(product["window_mode"], "aligned")
                    self.assertEqual(AUDIT["summarize_error"](spec, "failed")["window_mode"], "aligned")
                    entry, = audited_shape_entries({"raster_source": receipt, "entries": [product]}, "honua")
                    reference = entry["aligned_source"]
                    self.assertEqual((reference["column"], reference["row"]), (2, 4))
                    self.assertEqual(reference["source_width"], SOURCE_CELLS[name])
                    self.assertEqual(reference["bbox"], aligned_bbox(name))
                    self.assertEqual(compare_raster_evidence([entry, entry])[0], "Comparable")
                    self.assertEqual(compare_raster_evidence([{**entry, "aligned_source": {}}])[0], "Partial")
                    for field in ("sample_sha256", "mask_sha256", "transform"):
                        wrong = copy.deepcopy(entry)
                        if field == "transform":
                            wrong["decoded_pixels"]["transform"][0] += 0.05
                        else:
                            wrong["decoded_pixels"]["bands"][0][field] = "0" * 64
                        self.assertEqual(compare_raster_evidence([wrong, wrong])[0], "Not comparable")
                    off_grid = {**product, "url": product["url"].replace("-61.1", "-61.11")}
                    wrong, = audited_shape_entries({"raster_source": receipt, "entries": [off_grid]}, "honua")
                    self.assertEqual(compare_raster_evidence([wrong, wrong])[0], "Not comparable")
            with rasterio.open(source, "r+") as dst:
                dst.transform = from_origin(-61.202, 31.3, 0.05, 0.05)
                self.assertTrue(all(aligned_source(dst, name)["status"] == "unaligned" for name in SOURCE_CELLS))
