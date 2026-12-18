import base64
import hashlib
import io
import json
import math
import shutil
import subprocess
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


def replay(headers, counts, track="wms-getmap", server="honua"):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "run.log"
        records = [base64.b64encode(json.dumps(h).encode()).decode() for h in headers]
        path.write_text("".join(f'level=info msg="POINT_MAP {h} {"a"*64} AQ=="\n' for h in records))
        maps.standard(path, track, counts, server)


class SampleTests(unittest.TestCase):
    def test_projected_and_geographic_windows_cover_same_hotspots(self):
        clipped = False
        for scenario, width in (("small", 0.1), ("medium", 5), ("large", 30)):
            locations = set()
            for index in range(1024):
                def bounds(track):
                    params = maps.planned_sample("honua", track, scenario, index)["params"]
                    return list(map(float, params["BBOX"].split(",")))

                west, south, east, north = bounds("wms-getmap")
                self.assertAlmostEqual(east, min(west + width, 180))
                self.assertAlmostEqual(north, south + width)
                clipped |= east == 180
                for lon, lat in maps.HOTSPOTS:
                    if 0 <= round(lon - west, 4) <= width and abs(lon - west - (lat - south)) < 1e-8:
                        locations.add((lon, lat))
                        break
                else:
                    self.fail("wrong hotspot or diagonal jitter")
                for i, v in enumerate(bounds("wms-reprojection")):
                    angle = v / 6378137
                    actual = math.degrees(math.atan(math.sinh(angle)) if i % 2 else angle)
                    self.assertAlmostEqual(actual, (west, south, east, north)[i], delta=5e-9)
            self.assertEqual(locations, set(maps.HOTSPOTS))
        self.assertTrue(clipped)

    @patch.object(maps, "verify_png")
    def test_every_selected_timed_sample_once(self, check):
        def run(indices):
            headers = [maps.planned_sample("honua", "wms-getmap", "small", i) for i in indices]
            replay(headers, {"small": 257})

        run([1, 2, 0, 256])
        self.assertEqual(check.call_count, 4)
        for invalid in [[], [0, 1, 2], [0, 1, 2, 3], [0, 0, 1, 2, 256], [0, 1, 2, 256, 257]]:
            with self.assertRaises(ValueError):
                run(invalid)

    @patch.object(maps, "verify_png")
    def test_reject_swapped_and_relabelled_requests_before_pixel_checks(self, check):
        for track in maps.TRACKS:
            scenario, other = ("range", "like") if track == "wms-filtered" else ("small", "medium")
            sample = maps.planned_sample("honua", track, scenario, 0)
            other_server = maps.planned_sample("geoserver", track, scenario, 0)
            other_scenario = maps.planned_sample("honua", track, other, 0)
            next_request = maps.planned_sample("honua", track, scenario, 1)
            params = sample["params"]
            for bad in [
                other_server, dict(other_server, server="honua"),
                other_scenario, dict(other_scenario, scenario=sample["scenario"]),
                next_request, dict(next_request, iteration=0),
                dict(sample, track="wms-getmap" if track != "wms-getmap" else "wms-reprojection"),
                dict(sample, iteration=False), dict(sample, scenario="warmup"),
                dict(sample, params=dict(params, BBOX=next_request["params"]["BBOX"])),
                dict(sample, params=dict(params, WIDTH="255")),
                dict(sample, params=dict(params, EXTRA="unexpected")),
                dict(sample, request_sha256="0" * 64),
            ]:
                with self.subTest(track=track, bad=bad), self.assertRaises(ValueError):
                    replay([bad], {scenario: 1}, track)
        check.assert_not_called()

    @patch.object(maps, "verify_png")
    def test_substituting_another_valid_filter_is_rejected(self, check):
        for scenario in ["range", "like"]:
            samples = [maps.planned_sample("geoserver", "wms-filtered", scenario, i) for i in range(20)]
            filters = {sample["params"]["CQL_FILTER"] for sample in samples}
            self.assertGreater(len(filters), 1)
            sample = samples[0]
            filters.remove(sample["params"]["CQL_FILTER"])
            sample["params"]["CQL_FILTER"] = filters.pop()
            with self.assertRaisesRegex(ValueError, "differs from plan"):
                replay([sample], {scenario: 1}, "wms-filtered", "geoserver")
        check.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "JS request parity requires Node")
    def test_real_track_requests_match_replay_with_different_vu_and_warmup(self):
        # Import the actual track modules and their dependencies. Only k6 is stubbed.
        result = subprocess.run(["node", "--experimental-vm-modules", "--input-type=module", "-e", r"""
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';

const mocks = {
  'k6': 'export const check = (r, checks) => Object.values(checks).every(f => f(r));',
  'k6/execution': 'export default {scenario};',
  'k6/crypto': 'export default {sha256};',
  'k6/encoding': 'export default {b64encode};',
  'k6/http': 'export default {get};',
  'k6/metrics': 'export class Rate { add() {} } export class Trend extends Rate {}',
};
const body = Buffer.alloc(40);
body.set([137,80,78,71,13,10,26,10]);
body.write('IHDR', 12);
body.writeUInt32BE(256, 16);
body.writeUInt32BE(256, 20);
const sha256 = (v, format) => createHash('sha256').update(v).digest(format);
const rows = [];
for (const server of ['honua', 'geoserver']) {
  for (const track of ['wms-getmap', 'wms-reprojection', 'geoservices-export', 'wms-filtered']) {
    const requests = [], headers = [], scenario = {name: 'warmup', iterationInTest: 0};
    const context = vm.createContext({
      __ENV: {SERVER: server, WMS_FILTERED_ENCODING: 'cql', GEOSERVER_GSR_ENABLED: '1'},
      __VU: server === 'honua' ? 1 : 9, __ITER: server === 'honua' ? 210 : 8,
      scenario, sha256, b64encode: v => Buffer.from(v).toString('base64'),
      get(url, options) {
        assert.equal(options.redirects, 0);
        requests.push(url);
        return {status: 200, body, headers: {'Content-Type': 'image/png'}, timings: {duration: 1}};
      },
      console: {log(line) {
        const header = JSON.parse(Buffer.from(line.split(' ')[1], 'base64').toString());
        const target = requests.at(-1).replace(/^https?:\/\/[^/]+/, '');
        assert.equal(header.request_sha256, sha256(target, 'hex'));
        headers.push(header);
      }},
    });
    const modules = new Map();
    function load(name) {
      if (!modules.has(name)) {
        const src = mocks[name] || fs.readFileSync('src/tests/' + name, 'utf8');
        modules.set(name, new vm.SourceTextModule(src, {context, identifier: name}));
      }
      return modules.get(name);
    }
    const mod = load(track + '.js');
    await mod.link(load);
    await mod.evaluate();
    const suite = mod.namespace, scenarios = suite.options.scenarios;
    suite[scenarios.warmup.exec]();
    assert.equal(headers.length, 0);
    const warmup = requests.splice(0), first = [];
    for (const [name, spec] of Object.entries(scenarios)) {
      if (name === 'warmup') continue;
      scenario.name = name;
      for (const i of [0, 1, 2, 3, 256, 65536]) {
        scenario.iterationInTest = i;
        suite[spec.exec]();
        if (i === 0) first.push(requests.at(-1));
        assert.equal(headers.length, i === 3 ? 0 : 1);
        if (headers.length) rows.push([server, track, name, i, headers.pop()]);
      }
    }
    assert.equal(warmup.length, 3);
    assert.notDeepEqual(warmup, first);
  }
}
console.log(JSON.stringify(rows));
"""], cwd=maps.ROOT, capture_output=True, text=True, check=True)
        rows = json.loads(result.stdout)
        self.assertEqual(len(rows), 2 * 4 * 3 * 5)
        for server, track, name, iteration, header in rows:
            with self.subTest(server=server, track=track, name=name, iteration=iteration):
                expected = maps.planned_sample(server, track, name.split("_")[0], iteration)
                self.assertEqual(header, expected)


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

    def test_single_pixel_or_wrong_color_is_not_a_point_symbol(self):
        point = np.array([127])
        for size, rgb in [(0, (45, 105, 165)), (2, (45, 150, 165))]:
            image = Image.new("RGBA", (256, 256))
            ImageDraw.Draw(image).rectangle((127 - size, 127 - size, 127 + size, 127 + size), fill=(*rgb, 255))
            data = io.BytesIO()
            image.save(data, "PNG")
            with self.assertRaisesRegex(ValueError, "point symbol"):
                maps.check_pixels(data.getvalue(), point, point)

    @patch.object(maps, "verify_png", return_value=True)
    def test_renderer_preparation_checks_each_distinct_image_and_exact_count(self, verify):
        requests = {"map": {"id": "map", "operation": "GetMap", "bbox": [], "crs": "CRS:84"}}
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "pressure-probe.log"

            def write(variants):
                message = "RENDERER_PREPARATION " + json.dumps([{"id": "map", "variants": variants}])
                log.write_text(json.dumps({"msg": message}) + "\n")

            first = {"sha256": "a", "count": 128}
            second = {"sha256": "b", "count": 128}
            write([first, second])
            maps.renderer_preparation(log, requests, {})
            self.assertEqual([c.args[0] for c in verify.call_args_list], [first, second])
            for wrong in ([first], [first, first], [first, {**second, "count": 128.0}]):
                write(wrong)
                with self.assertRaisesRegex(ValueError, "warmup counts"):
                    maps.renderer_preparation(log, requests, {})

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

