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
    audited_shape_entries,
    compare_raster_evidence,
    verify_source_window,
)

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
    for (const selected of [false, true]) {
      const env = { SERVER: server, COG_EXPORT_FORMAT: 'tiff' };
      if (selected) env[suite === 'wcs' ? 'WCS_SCENARIOS' : 'COG_EXPORT_SCENARIOS'] = 'native256';
      const helpers = vm.createContext({__ENV: env});
      load('raster-helpers', helpers);
      const wms = vm.createContext({__ENV: env});
      load('wms-helpers', wms);
      const urls = [];
      const capture = new Error('request captured');
      const ctx = vm.createContext({ __ENV: env, Rate: function(){}, Trend: function(){},
        http: {get(url) { urls.push(url); throw capture; }}, rasterThresholds: () => ({}),
        durationToSeconds: () => 5, buildWcsGetCoverageRequest: wms.buildWcsGetCoverageRequest,
        buildBbox: helpers.buildBbox, NATIVE256_BBOX: helpers.NATIVE256_BBOX });
      load(suite, ctx);
      const scenarios = Object.values(ctx.options.scenarios).filter(s => s.tags.bbox_size);
      if (selected) for (const exec of [ctx.options.scenarios.warmup.exec, scenarios[0].exec, scenarios[0].exec]) {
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
                if row["selected"]:
                    env["WCS_SCENARIOS" if suite == "wcs" else "COG_EXPORT_SCENARIOS"] = "native256"
                with patch.dict(os.environ, env, clear=True):
                    config = AUDIT["ServerConfig"](name, f"http://{name}:8080")
                    specs = AUDIT["coverage_requests"](config, suite)
                self.assertEqual(row["ids"], [r["request"] for r in specs])
                lines = []
                metrics = {name: {suite: {scenario: {"rps": 10} for scenario in row["ids"]}}}
                REPORT["add_scenario_section"](lines, metrics, [name], suite, suite, "Window")
                self.assertEqual("native256 (repeated fixed window)" in "\n".join(lines), row["selected"])
                if not row["selected"]:
                    self.assertEqual(row["ids"], ["small", "medium", "large"] + (["hd512"] if suite == "cog-export" else []))
                    continue
                self.assertEqual(row["ids"], ["native256"])
                self.assertEqual(len(row["urls"]), 3)
                self.assertEqual(len(set(row["urls"])), 1)
                load_url, audit_url = urlsplit(row["urls"][0]), urlsplit(specs[0]["url"])
                self.assertEqual((load_url.netloc, load_url.path), (audit_url.netloc, audit_url.path))
                query = parse_qs(load_url.query)
                self.assertEqual(query, parse_qs(audit_url.query))
                if "SUBSET" in query:
                    self.assertEqual(query["SUBSET"], ["Long(-61.1,-48.3)", "Lat(18.3,31.1)"])
                    self.assertEqual(query["SCALESIZE"], ["i(256),j(256)"])
                elif "BBOX" in query:
                    self.assertEqual((query["BBOX"], query["WIDTH"], query["HEIGHT"]), ([NATIVE256_BBOX], ["256"], ["256"]))
                else:
                    self.assertEqual((query["bbox"], query["size"]), ([NATIVE256_BBOX], ["256,256"]))
                self.assertEqual(specs[0]["expected_dimensions"], {"width": 256, "height": 256})
                scenario, = [s for s in REPORT["TEST_DEFINITIONS"][suite]["scenarios"] if s["id"] == "native256"]
                self.assertEqual(scenario["tag_value"], "native256")
                self.assertIn("repeated fixed window", scenario["label"])


@unittest.skipUnless(importlib.util.find_spec("rasterio"), "Rasterio required")
class Native256SourceTests(unittest.TestCase):
    def test_actual_crop_samples_mask_and_grid_gate_equal_outputs(self):
        import numpy as np
        import rasterio
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin
        from rasterio.windows import from_bounds

        spec = {"family": "raster", "request": "native256", "suite": "wcs",
                "protocol": "wcs", "url": "http://test/wcs?COVERAGE=coverage_X&WIDTH=256"}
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
            # A different native pixel size still covers the fixed bounds, but would need resampling.
            with rasterio.open(source, "r+") as dst:
                dst.transform = from_origin(-61.2, 31.3, 0.1, 0.1)
            wrong_grid = verify_source_window(source, [spec], "honua", fetch)["native256"]
            self.assertEqual(wrong_grid["status"], "unaligned")
            self.assertEqual(compare_raster_evidence([{**entry, "native256_source": wrong_grid}])[0], "Not comparable")
