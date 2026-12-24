"""Check returned lookup features against the pinned fixture, in k6 and on replay."""

import base64
import json
import random
import runpy
import subprocess
import sys
import tempfile
import unittest
from array import array
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import identify_tolerance
import point_counts
from lookup_oracle import expected_features, lookup_problem

HARNESS = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const env = {GEOBENCH_POINT_FIXTURE_SHA256: "pinned", SERVER: "honua"};
function binary(text) {
  const raw = Buffer.from(text, "base64");
  return raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength);
}
function load(name, imports = {}) {
  const hash = {"point-counts": "INDEX_HASH", "fixture-lookup": "POSITIONS_HASH"}[name];
  const source = fs.readFileSync("src/tests/" + name + ".js", "utf8")
    .replace(/^import [^;]*;/gm, "").replace(/export (var|function) /g, "$1 ")
    .replace(new RegExp("var " + hash + ' = "[0-9a-f]+"'), "var " + hash + ' = "ok"');
  const context = {__ENV: env, console, open: path => binary(input[path]), sha256: () => "ok", ...imports};
  vm.runInNewContext(source, context, {filename: name + ".js"});
  return context;
}
const lookups = load("feature-lookup");
const counts = load("point-counts");
const seeds = load("deterministic");
const helpers = load("helpers", {...seeds, expectedPointCount: counts.expectedPointCount});
const fixture = load("fixture-lookup", {...seeds, HOTSPOTS: input.hotspots || helpers.HOTSPOTS, randomBbox: helpers.randomBbox});
"""
STANDARD = HARNESS + r"""
assert.equal(fixture.hasLookupOracle(), true);
const offsets = (point, [x, y]) => [Math.abs(point[0] - x) / 100, Math.abs(point[1] - y) / 100];
const inSquare = (radius, ...point) => Math.max(...offsets(...point)) <= radius;
const inCircle = (radius, ...point) => Math.hypot(...offsets(...point)) <= radius;
let emptyIsRight = 0, limited = 0, corners = 0;
// The view is 25,600 microdegrees wide, so one of its 256 pixels is 100 microdegrees.
for (const [west, south] of input.corners) {
  const bbox = [west, south, west + 25600, south + 25600].map(edge => (edge / 1e6).toFixed(4)).join(",");
  const center = [west + 12850, south + 25600 - 12850];
  const oracle = fixture.fixtureOracle({bbox, imageSize: 256, column: 128.5, row: 128.5, tolerance: 3, limit: 10});
  const within = (inside, radius) => input.points.flatMap((point, i) => inside(radius, point, center) ? [i + 1] : []);
  const required = within(inCircle, 2), allowed = within(inSquare, 4);
  const searches = [within(inCircle, 3), within(inSquare, 3)];
  const outside = input.points.findIndex((point, i) => !allowed.includes(i + 1)) + 1;
  const judge = ids => lookups.lookupFailure(lookups.returnedIds(ids.map(id => ({feature_name: "feature_" + id}))), oracle);
  assert.deepEqual([...oracle.required()].sort((a, b) => a - b), required);
  for (const answer of [required, ...searches, allowed]) assert.equal(judge(answer.slice(0, 10)), null);
  assert.equal(judge([]), required.length ? "missing feature at the lookup position" : null);
  assert.equal(judge([outside]), "feature outside the lookup position");
  if (required.length && required.length < 10) assert.equal(judge(required.slice(1)), "missing feature at the lookup position");
  if (allowed.length > 10) assert.equal(judge(allowed), "more features than requested");
  emptyIsRight += required.length === 0;
  limited += allowed.length > 10;
  corners += searches[1].length > searches[0].length;
}
assert.ok(emptyIsRight > 0 && limited > 0 && corners > 0, JSON.stringify({emptyIsRight, limited, corners}));
env.SERVER = "qgis";
assert.equal(fixture.hasLookupOracle(), false);
"""
POSITIONS = HARNESS + r"""
const lookups_ = [[0.1, 128.5, 3, 10], [5, 128.5, 3, 10], [30, 128.5, 3, 10], [0.25, 128, 2, Infinity], [1, 128, 5, Infinity]];
const seen = new Set();
for (const [sizeDeg, column, tolerance, limit] of lookups_) {
  for (let iteration = 0; iteration < 200; iteration++) {
    seeds.__VU = 1 + iteration % 7;
    seeds.__ITER = iteration;
    const position = {imageSize: 256, column, row: column};
    const bbox = fixture.lookupBbox({sizeDeg, salt: 0x901, ...position});
    const [west, south, east, north] = bbox.split(",").map(Number);
    assert.ok(Math.abs(east - west - sizeDeg) < 2e-6 && Math.abs(north - south - sizeDeg) < 2e-6, bbox);
    assert.equal(bbox, fixture.lookupBbox({sizeDeg, salt: 0x901, ...position}));
    const oracle = fixture.fixtureOracle({bbox, tolerance, limit, ...position});
    assert.equal(lookups.lookupFailure([], oracle), "missing feature at the lookup position", bbox);
    seen.add(bbox);
  }
}
assert.equal(seen.size, 1000);
"""
TRACKS = HARNESS + r"""
let body, bbox = "0,0,0.0256,0.0256", url;
const empties = [];
const outcomes = [];
const common = {
  ...lookups, ...fixture, lookupBbox: () => bbox, lookupThresholds: () => ({}), recordFoundFeatures: count => empties.push(count),
  isolatedSchedule: value => value, startRequest: value => value,
  Trend: class {add() {}}, recordOutcome: (_, ok) => outcomes.push(ok),
  check: (response, checks) => Object.values(checks).every(test => test(response)),
  http: {get: () => ({status: 200, body: "{}", headers: {"Content-Type": "application/json"}, timings: {duration: 1}, json: () => body})},
};
const info = load("wms-getfeatureinfo", {...common, RASTER_SIZES: {small: 1, medium: 1, large: 1},
  buildGetFeatureInfoRequest: (_, params) => { assert.deepEqual([params.i, params.j, params.featureCount], [128, 128, 10]); return {}; }});
const geoservices = load("geoservices-helpers", common);
const identify = load("geoservices-identify", {...common, ...geoservices});
const named = ids => ids.map(id => ({feature_name: "feature_" + id}));
function accepted(run, value) {
  body = value;
  run();
  return outcomes.pop();
}
const collection = ids => ({type: "FeatureCollection", features: named(ids).map(properties => ({type: "Feature", properties}))});
const results = ids => ({results: named(ids).map(attributes => ({attributes}))});
// Fixture: feature 1 is at the position, feature 2 is 3 pixels away, feature 3 is 9 pixels away.
for (const [run, wrap] of [[info.smallGetFeatureInfo, collection], [identify.mediumIdentify, results]]) {
  for (const [ids, valid] of [[[1], true], [[1, 2], true], [[], false], [[2], false], [[1, 3], false], [[1, 1], false]]) {
    empties.length = 0;
    assert.equal(accepted(run, wrap(ids)), valid, JSON.stringify(ids));
    assert.deepEqual(empties, valid ? [ids.length] : []);
  }
}
"""


def run_harness(script, points, **values):
    rows = [(x, y, "park", 0) for x, y in points]
    payload = {"./point-counts.bin": base64.b64encode(point_counts.build(rows)).decode(),
               "./point-positions.bin": base64.b64encode(point_counts.positions(rows)).decode(), "points": points, **values}
    subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps(payload), text=True, cwd=ROOT, check=True)


class LookupTests(unittest.TestCase):
    def test_generated_positions_match_a_scan_of_the_points(self):
        rng = random.Random(4)
        points = [(rng.randrange(100_000), rng.randrange(100_000)) for _ in range(4000)]
        corners = [[100 * rng.randrange(-100, 800), 100 * rng.randrange(-100, 800)] for _ in range(300)]
        corners.append([500_000, 500_000])
        run_harness(STANDARD, points + [(center[0] + 12_850, center[1] + 12_750) for center in corners[:3] for _ in range(12)],
                    corners=corners)

    def test_both_lookup_tracks_reject_empty_missing_and_distant_features(self):
        run_harness(TRACKS, [(12_830, 12_770), (13_130, 12_770), (13_730, 12_770)])

    def test_positions_are_in_feature_order(self):
        data = array("i")
        data.frombytes(point_counts.positions([(5, -6, "park", 0), (1, 2, "road", 0), (-1, 9, "road", 0)]))
        self.assertEqual([5, -6, 1, 2, -1, 9, 3, 1, 2], data.tolist())

    def test_every_generated_lookup_has_a_feature_to_find(self):
        rng = random.Random(5)
        hotspots = [{"lon": -73.98, "lat": 40.75}, {"lon": 151.21, "lat": -33.87}]
        points = [(round((spot["lon"] + rng.uniform(-6, 6)) * 1e6), round((spot["lat"] + rng.uniform(-6, 6)) * 1e6))
                  for spot in hotspots for _ in range(1500)]
        run_harness(POSITIONS, points, hotspots=hotspots)

    def test_empty_answers_are_recorded_for_each_row(self):
        script = HARNESS + r"""
const samples = [];
const outcome = load("lookup-outcome", {outcomeThresholds: names => Object.fromEntries(names.map(name => ["errors{" + name + "}", []])),
  Rate: class {constructor(name) {this.name = name;} add(value) {samples.push([this.name, value]);}}});
outcome.recordFoundFeatures(0);
outcome.recordFoundFeatures(2);
assert.deepEqual(samples, [["empty_answers", true], ["empty_answers", false]]);
assert.deepEqual(Object.keys(outcome.lookupThresholds(["bbox_size:small"])), ["errors{bbox_size:small}", "empty_answers{bbox_size:small}"]);
"""
        run_harness(script, [(1, 1)])

    def test_the_corpus_lists_the_features_of_the_pinned_fixture(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stderr(StringIO()):
            source = Path(folder) / "init.sql"
            runpy.run_path(str(ROOT / "data/small/generate.py"))["generate"](source, 100_000)
            rows = point_counts.fixture(source.read_bytes())
            points = [(number, x / 1e6, y / 1e6) for number, (x, y, *_) in enumerate(rows, 1)]
        self.assertEqual((identify_tolerance.FEATURE, identify_tolerance.LONGITUDE, identify_tolerance.LATITUDE),
                         points[identify_tolerance.FEATURE - 1])
        self.assertEqual([identify_tolerance.FEATURE], [number for number, x, y in points if max(
            abs(x - identify_tolerance.LONGITUDE), abs(y - identify_tolerance.LATITUDE)) < identify_tolerance.VIEW_DEGREES / 2])
        corpus = json.loads((ROOT / "config/raster-corpus-v1.json").read_text())
        lookups = [request for request in corpus["requests"] if request["operation"] == "GetFeatureInfo"]
        self.assertEqual(3, len(lookups))
        for request in lookups:
            self.assertTrue(request["required_ids"])
            self.assertEqual(expected_features(request, points), {key: request[key] for key in ("required_ids", "allowed_ids")})

    def test_replay_applies_the_same_rule(self):
        request = {"feature_count": 3, "required_ids": [7], "allowed_ids": [5, 7, 9, 11]}
        for ids, problem in (([7], None), ([5, 7], None), ([5, 9, 11], None), ([], "missed"), ([5], "missed"), ([7, 8], "outside"),
                             ([7, 7], "repeated"), ([5, 7, 9, 11], "too many"), (None, "no record"), ([True], "no record")):
            with self.subTest(ids=ids):
                found = lookup_problem(ids, request)
                self.assertTrue(problem in found if problem else found is None, found)


if __name__ == "__main__":
    unittest.main()
