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

from png_fixture import transparent_png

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
                def bounds(track, scenario=scenario, index=index):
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
    def test_strict_sample_header_and_json_log_envelope(self, check):
        header = json.dumps(maps.planned_sample("honua", "wms-getmap", "small", 0))

        def record(raw):
            encoded = base64.b64encode(raw.encode()).decode()
            return json.dumps({"msg": f'POINT_MAP {encoded} {"a"*64} AQ=='})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"
            path.write_text(record(header))
            maps.standard(path, "wms-getmap", {"small": 1}, "honua")
            with self.assertRaises(maps.MissingSamples) as missing:
                maps.standard(path, "wms-getmap", {"small": 1, "medium": 300}, "honua")
            self.assertEqual({"medium": 4}, missing.exception.measured)
            self.assertEqual(["small"], list(missing.exception.samples))
            check.reset_mock()
            for bad, reason in [
                (record(header).replace('"msg":', '"msg": "other", "msg":'), "duplicate k6 log"),
                (record(header.replace('"BBOX":', '"BBOX": "other", "BBOX":')), "duplicate point map header"),
                (record(header.replace('"iteration": 0', '"iteration": 1e999')), "non-finite point map header"),
            ]:
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    path.write_text(bad)
                    maps.standard(path, "wms-getmap", {"small": 1}, "honua")
            check.assert_not_called()

    @patch.object(maps, "verify_png", return_value=maps.PixelEvidence(True, 0, 0))
    def test_strict_renderer_and_preflight_receipts(self, verify):
        corpus = json.loads((maps.ROOT / "config/raster-corpus-v1.json").read_text())
        manifest = {"corpus": corpus, "scenarios": []}
        receipts = [{"id": r["id"], "variants": [{"sha256": "a", "count": 256}]}
                    for r in corpus["requests"] if r["operation"] == "GetMap"]
        renderer = "RENDERER_PREPARATION " + json.dumps(receipts)
        rows = json.dumps([{"id": r["id"], "operation": r["operation"], "crs": r["crs"], "failure": None}
                           for r in corpus["requests"]])
        preflight = "PREFLIGHT " + rows
        with tempfile.TemporaryDirectory() as tmp:
            attempt = Path(tmp) / "pair"
            attempt.mkdir()
            pressure_log = attempt / "pressure-probe.log"
            preflight_log = attempt / "preflight.log"
            preflight_file = attempt / "preflight-preflight.json"
            pressure_log.write_text(json.dumps({"msg": renderer}) + "\n" + json.dumps({"msg": preflight}))
            preflight_log.write_text(json.dumps({"msg": preflight}))
            preflight_file.write_text(rows)
            (attempt / "pressure-probe-preflight.json").write_text(rows)

            def replay_pair():
                maps.sustained(Path(tmp), manifest, [{"id": "pair"}])

            replay_pair()
            self.assertEqual(verify.call_count, len(receipts) * 3)
            duplicate = preflight.replace('"failure":', '"failure": "invalid", "failure":', 1)
            for path, bad, reason in [
                (pressure_log, json.dumps({"msg": renderer.replace('"count":', '"count": 1, "count":', 1)}),
                 "duplicate RENDERER_PREPARATION"),
                (pressure_log, json.dumps({"msg": renderer, "extra": math.nan}), "non-finite k6 log"),
                (preflight_log, json.dumps({"msg": duplicate}), "duplicate PREFLIGHT"),
                (preflight_log, json.dumps({"msg": preflight.replace("null", "Infinity", 1)}), "non-finite PREFLIGHT"),
                (preflight_file, duplicate.removeprefix("PREFLIGHT "), "duplicate .*preflight.json"),
            ]:
                original = path.read_text()
                path.write_text(bad)
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    replay_pair()
                path.write_text(original)

    @patch.object(maps, "verify_png")
    def test_sustained_pairs_only_selected_measurement_maps(self, verify):
        corpus = json.loads((maps.ROOT / "config/raster-corpus-v1.json").read_text())
        fixed, mixed, info = "wms-getmap-small", "mixed:vus:10", "wms-getfeatureinfo-small"
        scenarios = [mixed, fixed, "mixed:vus:1", info]
        manifest = {"corpus": corpus, "scenarios": scenarios}
        names = ["preflight", "pressure-probe"]
        names.extend(f"{s}-{phase}" for s in scenarios for phase in ("warmup", "measurement"))
        verify.side_effect = lambda row, *_: maps.PixelEvidence(True, row["edge"], row["edge"])

        def edge(rep, server, name, request):
            # Every preflight includes the whole corpus, even requests outside the timed mix.
            if (not name.endswith("-measurement") or name == f"{info}-measurement"
                    or request == "wms-reprojection-large"
                    or (name == f"{fixed}-measurement" and request != fixed)):
                return int(server == "honua")
            if name == "mixed:vus:1-measurement":
                return rep  # Identical within each pair, different across pairs.
            return int((rep, server, name, request) in {
                (1, "geoserver", f"{mixed}-measurement", "wms-reprojection-small"),
                (2, "honua", f"{mixed}-measurement", "wms-getmap-medium"),
                (2, "honua", f"{fixed}-measurement", fixed),
            })

        with tempfile.TemporaryDirectory() as tmp, patch.object(maps, "renderer_preparation"):
            attempts = []
            for rep, order in enumerate((["honua", "geoserver"], ["geoserver", "honua"]), 1):
                for server in order:
                    folder = Path(tmp) / f"pair{rep}-{server}"
                    folder.mkdir()
                    attempts.append({"id": folder.name, "server": server, "repetition": rep})
                    for name in names:
                        rows = json.dumps([{"id": r["id"], "operation": r["operation"], "crs": r["crs"],
                                            "failure": None, "edge": edge(rep, server, name, r["id"])}
                                           for r in corpus["requests"]])
                        (folder / f"{name}-preflight.json").write_text(rows)
                        (folder / f"{name}.log").write_text(json.dumps({"msg": "PREFLIGHT " + rows}))
            failures = maps.sustained(Path(tmp), manifest, attempts)
            maps_per_window = sum(r["operation"] == "GetMap" for r in corpus["requests"])
            self.assertEqual(verify.call_count, len(attempts) * len(names) * maps_per_window)
            self.assertEqual(set(failures), {mixed, fixed})
            self.assertEqual(len(failures[fixed]), 1)
            self.assertRegex(failures[fixed][0], "pair 2.*wms-getmap-small")
            self.assertEqual(len(failures[mixed]), 2)
            self.assertRegex(failures[mixed][0], "pair 1.*wms-reprojection-small")
            self.assertRegex(failures[mixed][1], "pair 2.*wms-getmap-medium")
            with self.assertRaisesRegex(ValueError, "unpaired"):
                maps.sustained(Path(tmp), manifest, attempts[:-1])
            with self.assertRaisesRegex(ValueError, "duplicate"):
                maps.sustained(Path(tmp), manifest, attempts + attempts[:1])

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
  'k6': 'export const check = (r, checks) => observe(Object.values(checks).every(f => f(r)));',
  'k6/execution': 'export default {scenario};',
  'k6/crypto': 'export const sha256 = globalThis.sha256; export default {sha256};',
  'k6/encoding': 'export default {b64encode};',
  'k6/http': 'export default {get};',
  'k6/metrics': 'export class Rate { add() {} } export class Trend extends Rate {} export class Counter extends Rate {} export class Gauge extends Rate {}',
};
const png = Buffer.from(process.argv[1], 'base64');
const corrupt = Buffer.from(png);
corrupt[corrupt.length - 1] ^= 1;
const sha256 = (v, format) => createHash('sha256').update(v).digest(format);
const rows = [];
for (const server of ['honua', 'geoserver']) {
  for (const track of ['wms-getmap', 'wms-reprojection', 'geoservices-export', 'wms-filtered']) {
    const requests = [], headers = [], checks = [], scenario = {name: 'warmup', iterationInTest: 0};
    let body = png;
    const context = vm.createContext({
      __ENV: {SERVER: server, WMS_FILTERED_ENCODING: 'cql', GEOSERVER_GSR_ENABLED: '1'},
      __VU: server === 'honua' ? 1 : 9, __ITER: server === 'honua' ? 210 : 8,
      scenario, sha256, b64encode: v => Buffer.from(v).toString('base64'),
      observe(ok) { checks.push(ok); return ok; },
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
    assert.deepEqual(checks.splice(0), [true, true, true]);
    const warmup = requests.splice(0), first = [];
    for (const [name, spec] of Object.entries(scenarios)) {
      if (name === 'warmup') continue;
      scenario.name = name;
      for (const i of [0, 1, 2, 3, 256, 65536]) {
        scenario.iterationInTest = i;
        suite[spec.exec]();
        assert.deepEqual(checks.splice(0), [true]);
        if (i === 0) first.push(requests.at(-1));
        assert.equal(headers.length, i === 3 ? 0 : 1);
        if (headers.length) rows.push([server, track, name, i, headers.pop()]);
      }
      // Iteration 3 is unsampled. Its live checks must still catch truncation.
      scenario.iterationInTest = 3;
      for (const invalid of [png.subarray(0, 33), png.subarray(0, -12), corrupt, Buffer.concat([png, Buffer.alloc(1)])]) {
        body = invalid;
        suite[spec.exec]();
        assert.deepEqual(checks.splice(0), [false]);
        assert.equal(headers.length, 0);
      }
      body = png;
    }
    assert.equal(warmup.length, 3);
    assert.notDeepEqual(warmup, first);
  }
}
console.log(JSON.stringify(rows));
""", base64.b64encode(transparent_png()).decode()], cwd=maps.ROOT, capture_output=True, text=True, check=True)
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

    def test_antimeridian_overlap_requires_matching_points_and_paired_edges(self):
        for crs, half in (("CRS:84", 180), ("EPSG:3857", math.pi * 6378137)):
            step = half / 1536  # 30-degree map, half a pixel short of the antimeridian
            for side, col in ((-1, -1), (1, 256)):
                west = -half + 0.5 * step if side < 0 else half - 256.5 * step
                bounds = (west, 0, west + 256 * step, 256)
                remote = side * (-half + 0.25 * step)
                xs = np.array([west + 100.25 * step, remote, remote])
                order = xs.argsort()
                coords = {crs: (xs[order], np.array([155.75, 185.75, 125.75])[order])}
                data = (coords, None, np.array([True, True, False])[order], None)
                with self.subTest(crs=crs, side=side), patch.object(maps, "fixture", return_value=data):
                    x, y = maps.centers(bounds, crs, "category = 'park'")
                    inside, wrapped = (100, 100), (col, 70)
                    self.assertCountEqual(zip(x, y), [inside, wrapped])
                    clipped = maps.inspect_pixels(self.png([inside]), x, y)
                    included = maps.inspect_pixels(self.png([inside, wrapped]), x, y)
                    self.assertTrue(maps.different_edge_coverage(clipped, included))
                    with self.assertRaisesRegex(ValueError, "missing point symbols"):
                        maps.check_pixels(self.png([wrapped]), x, y)
                    for wrong in [(col, 130), (col, 180)]:
                        with self.assertRaisesRegex(ValueError, "unexpected ink"):
                            maps.check_pixels(self.png([inside, wrong]), x, y)

    def test_antimeridian_copies_only_in_exterior_margin(self):
        step = 0.125
        coords = {"CRS:84": (np.array([-180 + 0.25 * step]), np.array([100]))}
        with patch.object(maps, "fixture", return_value=(coords, None, None, None)):
            # A copy inside the map cannot supply a new mandatory center.
            for gap, expected in [(-1, []), (0, [(256, 156)]), (5.5, [(261, 156)]), (5.9, []), (7, [])]:
                east = 180 - gap * step
                with self.subTest(gap=gap):
                    xy = maps.centers((east - 256 * step, 0, east, 256), "CRS:84", "")
                    self.assertEqual(list(zip(*xy)), expected)

    def test_paired_edges_compare_locations_on_common_iterations_only(self):
        inside = [(100, 150)]
        outside = [(-1, 65), (256, 88), (130, -1), (8, 256)]
        x, y = np.array(inside + outside).T

        def samples(server, rows):
            with tempfile.TemporaryDirectory() as tmp, patch.object(maps, "centers", return_value=(x, y)):
                log = Path(tmp) / "maps.log"
                lines = []
                for i, points in enumerate(rows):
                    plan = maps.planned_sample(server, "geoservices-export", "small", i)
                    header = base64.b64encode(json.dumps(plan).encode()).decode()
                    png = self.png(inside + points)
                    lines.append(f"POINT_MAP {header} {hashlib.sha256(png).hexdigest()} "
                                 f"{base64.b64encode(png).decode()}\n")
                log.write_text("".join(reversed(lines)))
                return maps.standard(log, "geoservices-export", {"small": len(rows)}, server)

        honua = samples("honua", [outside, [], outside])
        self.assertEqual(maps.edge_mismatches(honua, samples("geoserver", [outside, []])), {})
        for point in outside:
            with self.subTest(point=point):
                omitted = [p for p in outside if p != point]
                mismatch = samples("geoserver", [omitted, []])
                for first, second in ((honua, mismatch), (mismatch, honua)):
                    self.assertIn("sample 0", maps.edge_mismatches(first, second)["small"])
        # Equal amounts of paint at different locations are not equivalent.
        left = samples("honua", [[], outside[:1]])
        right = samples("geoserver", [[], outside[1:2]])
        self.assertIn("sample 1", maps.edge_mismatches(left, right)["small"])

    def test_edge_marks_near_visible_centers_are_ambiguous(self):
        outside = (-1, 70)
        for distance in (4, 5):
            inside = (distance, 70)
            x, y = np.array([inside, outside]).T
            with self.subTest(distance=distance):
                clipped = maps.inspect_pixels(self.png([inside]), x, y)
                included = maps.inspect_pixels(self.png([inside, outside]), x, y)
                self.assertEqual(maps.different_edge_coverage(clipped, included), distance > 4)

    def test_edge_comparison_allows_antialiasing_but_never_wraps(self):
        def fringe(x, y, alpha):
            image = Image.new("RGBA", (256, 256))
            image.putpixel((x, y), (45, 105, 165, alpha))
            raw = io.BytesIO()
            image.save(raw, "PNG")
            evidence = maps.inspect_pixels(raw.getvalue(), np.array([-1, 256]), np.array([64, 64]))
            return {"like": {256: evidence}}

        solid = fringe(0, 64, 225)
        self.assertFalse(maps.edge_mismatches(solid, fringe(1, 65, 16)))
        self.assertFalse(maps.edge_mismatches(fringe(0, 64, 224), fringe(0, 64, 0)))
        for other in (fringe(255, 64, 255), fringe(0, 64, 15)):
            self.assertIn("sample 256", maps.edge_mismatches(solid, other)["like"])

    def test_clipped_symbols_still_need_area_and_color(self):
        # Supersample a five-pixel disc, placing its center on the outer
        # pixel boundary to exercise antialiasing and maximum clipping.
        disc = Image.new("RGBA", (48, 48))
        ImageDraw.Draw(disc).ellipse((4, 4, 43, 43), fill=(45, 105, 165, 255))
        disc = disc.resize((6, 6), Image.Resampling.BOX)

        def check(image, x, y):
            data = io.BytesIO()
            image.save(data, "PNG")
            return maps.check_pixels(data.getvalue(), np.array([x]), np.array([y]))

        for x, y in ((0, 0), (255, 255), (0, 255), (255, 0), (128, 0), (128, 255), (1, 128), (254, 128)):
            with self.subTest(center=(x, y)):
                image = Image.new("RGBA", (256, 256))
                image.paste(disc, (x - 3 + int(x >= 254), y - 3 + int(y >= 254)))
                self.assertTrue(check(image, x, y))
                for dot in ((45, 105, 165, 255), (255, 0, 0, 128)):
                    image = Image.new("RGBA", (256, 256))
                    image.putpixel((x, y), dot)
                    with self.assertRaisesRegex(ValueError, "insufficient point symbol area"):
                        check(image, x, y)

        # Outside centers can leave a fringe of ink or be clipped entirely.
        for x in (-1, 256):
            image = Image.new("RGBA", (256, 256))
            self.assertFalse(check(image, x, 128))
            image.paste(disc, (x - 3, 125))
            self.assertFalse(check(image, x, 128))

    def test_single_pixel_or_wrong_color_is_not_a_point_symbol(self):
        point = np.array([127])
        for size, rgb in [(0, (45, 105, 165)), (2, (45, 150, 165))]:
            image = Image.new("RGBA", (256, 256))
            ImageDraw.Draw(image).rectangle((127 - size, 127 - size, 127 + size, 127 + size), fill=(*rgb, 255))
            data = io.BytesIO()
            image.save(data, "PNG")
            with self.assertRaisesRegex(ValueError, "point symbol"):
                maps.check_pixels(data.getvalue(), point, point)

    @patch.object(maps, "verify_png", return_value=maps.PixelEvidence(True, 0, 0))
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
