"""Compare the Python-built k6 point index against direct scans of synthetic rows."""

import base64
import json
import random
import subprocess
import sys
import unittest

from test_standard_feature_validation import HARNESS, ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import point_counts

INDEX_HARNESS = r"""
const counts = load("point-counts");
const fixtures = JSON.parse(fs.readFileSync(0, "utf8")).map(({points, index}) => {
  const raw = Buffer.from(index, "base64");
  const data = new Int32Array(raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength));
  const count = counts.pointIndex(data);
  function checkBounds(bounds) {
    const [west, south, east, north] = bounds;
    const expected = points.filter(([x, y]) =>
      west <= x / 1e6 && x / 1e6 <= east && south <= y / 1e6 && y / 1e6 <= north
    ).length;
    const actual = count(bounds, null, ogc.CATEGORIES);
    assert.equal(actual, expected, JSON.stringify({bounds, rows: points.length}));
    return actual;
  }
  return {points, data, count, checkBounds};
});
"""


def run_counts(fixtures, script):
    payload = [
        {"points": rows, "index": base64.b64encode(point_counts.build(iter(rows))).decode("ascii")}
        for rows in fixtures
    ]
    subprocess.run(
        ["node", "--input-type=module", "-e", HARNESS + INDEX_HARNESS + script],
        input=json.dumps(payload), text=True, cwd=ROOT, check=True,
    )


class PointCountTests(unittest.TestCase):
    def test_random_longitude_guard_preserves_closed_point_sets(self):
        west, east, south, north = 150_627_100, 151_996_000, -34_452_900, -33_084_000
        rows = [(x, y, "road", 0) for x in (west - 1, west, east, east + 1)
                for y in (south - 1, south, north, north + 1)]
        run_counts([rows], r"""
const [{checkBounds}] = fixtures;
const original = "150.6271,-34.4529,151.9960,-33.0840";
ogc.randomBbox = () => original;
ogc.expectedPointCount = checkBounds;
assert.equal(ogc.randomPointBbox(1, 1), original);
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
for (env.SERVER of ["honua", "geoserver"]) {
  const padded = ogc.randomPointBbox(1, 1);
  assert.equal(padded, "150.6270999999,-34.4529,151.9960000001,-33.0840");
  assert.equal(checkBounds(original.split(",").map(Number)), 4);
  assert.equal(checkBounds(padded.split(",").map(Number)), 4);
  const rolled = padded.split(",").map(Number);
  for (const i of [0, 2]) rolled[i] = (rolled[i] + 180) % 360 - 180;
  assert.equal(checkBounds(rolled), 4);
  assert.ok(decodeURIComponent(ogc.buildItemsUrl({bbox: original}).url).includes(original));
}
env.SERVER = "qgis";
assert.equal(ogc.randomPointBbox(1, 1), original);
env.SERVER = "honua";
ogc.COLLECTION = "custom";
assert.equal(ogc.randomPointBbox(1, 1), original);
ogc.COLLECTION = "bench_points";
env.HONUA_NUMBER_MATCHED_POLICY = "Unknown";
assert.equal(ogc.randomPointBbox(1, 1), original);
env.HONUA_NUMBER_MATCHED_POLICY = "Exact";
ogc.randomBbox = () => "-180.0000,-90.0000,180.0000,90.0000";
assert.equal(ogc.randomPointBbox(1, 1), "-180.0000000000,-90.0000,180.0000000000,90.0000");
""")

    def test_closed_tokyo_edges_and_rounded_wfs_anchor_windows(self):
        # Four corners on the query and one point a microdegree beyond each edge.
        outside = [
            (139_639_999, 35_690_000), (139_740_001, 35_690_000),
            (139_690_000, 35_639_999), (139_690_000, 35_740_001),
            (72_476_990, -5_462_423), (70_000_000, -7_000_000), (60_000_000, -8_000_000),
        ]
        corners = [(x, y) for x in (139_640_000, 139_740_000) for y in (35_640_000, 35_740_000)]
        rows = [[(x, y, "park", 0) for x, y in points] for points in (outside, outside + corners)]
        run_counts(rows, r"""
const tokyo = [139.64, 35.64, 139.74, 35.74];
assert.equal(fixtures[0].checkBounds(tokyo), 0);
assert.equal(fixtures[1].checkBounds(tokyo), 4);
for (const {checkBounds} of fixtures) {
  assert.equal(checkBounds([72.42699, -5.51242, 72.52699, -5.41242]), 1);
  assert.equal(checkBounds([69.97699, -7.96242, 74.97699, -2.96242]), 2);
  assert.equal(checkBounds([57.47699, -20.46242, 87.47699, 9.53758]), 3);
}
""")

    def test_random_timed_boxes_categories_and_every_temperature_window(self):
        rng = random.Random(42)
        centers = [
            (-73_980_000, 40_750_000), (2_350_000, 48_860_000), (139_690_000, 35_690_000),
            (-46_630_000, -23_550_000), (151_210_000, -33_870_000), (72_476_990, -5_462_423),
            (13_042_113, 66_505_049), (-48_660_416, -11_876_474), (24_184_819, 33_328_855),
            (-28_022_412, -51_741_398),
        ]
        rows = []
        for x, y in centers:
            for _ in range(80):
                d = rng.choice((100_000, 5_000_000, 20_000_000))
                rows.append((x + rng.randint(-d, d), y + rng.randint(-d, d),
                             rng.choice(point_counts.CATEGORIES), rng.randint(-2000, 5000)))
        rows.extend((0, 0, "road", t) for t in (-2000, -1000, -999, -1, 0, 1, 999, 1000, 4000, 5000))
        rows.append((13_000_000, 90_000_000, "water", 1000))
        run_counts([rows], r"""
const [{points, count, checkBounds}] = fixtures;
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
function comparePointWindows(size, salt) {
  const raw = ogc.randomBbox(size, salt).split(",").map(Number);
  const adjusted = ogc.randomPointBbox(size, salt).split(",").map(Number);
  assert.ok(adjusted[0] <= raw[0] && adjusted[2] >= raw[2]);
  assert.deepEqual(adjusted.map(n => Math.round(n * 1e6)), raw.map(n => Math.round(n * 1e6)));
  assert.equal(checkBounds(adjusted), checkBounds(raw));
}
for (let salt = 0; salt < 120; salt++) {
  for (const size of [0.1, 5, 30]) {
    comparePointWindows(size, salt);
    checkBounds(wfs.randomWfsBbox(size, salt).split(",").map(Number));
  }
  const mixedSize = random.deterministicRange(0.5, 10.5, salt);
  comparePointWindows(mixedSize, salt);
}
checkBounds([-3, 62, 27, 90]);
checkBounds([-180, -90, 180, 90]);
for (const value of ogc.CATEGORIES) {
  const expected = points.filter(([, , category]) => category === value).length;
  assert.equal(count(null, {type: "eq", field: "category", value}, ogc.CATEGORIES), expected, value);
}
for (let tenth = -200; tenth <= 400; tenth++) {
  const filter = {type: "between", field: "temperature", low: tenth / 10, high: (tenth + 100) / 10};
  const expected = points.filter(([, , , t]) => tenth * 10 <= t && t <= tenth * 10 + 1000).length;
  assert.equal(count(null, filter, ogc.CATEGORIES), expected, JSON.stringify(filter));
}
""")

    def test_word_boundaries_and_duplicate_coordinates(self):
        # Repeated values span 32-bit words, including an exact end-of-index query.
        rows = [(i // 2 * 10_000, (i // 2 % 7 - 3) * 10_000, "farm", 0) for i in range(65)]
        run_counts([rows[:n] for n in (1, 31, 32, 33, 63, 64, 65)], r"""
for (const {points, checkBounds} of fixtures) {
  for (const [x, y] of points) {
    checkBounds([0, -90, x / 1e6, y / 1e6]);
    checkBounds([x / 1e6, y / 1e6, 180, 90]);
    checkBounds([x / 1e6, y / 1e6, x / 1e6, y / 1e6]);
  }
  assert.equal(checkBounds([-180, -90, 180, 90]), points.length);
}
""")

    def test_invalid_index_and_unsupported_queries_fail_closed(self):
        with self.assertRaises(ValueError):
            list(point_counts.fixture(b"unverified SQL"))
        with self.assertRaises(ValueError):
            point_counts.build([])
        with self.assertRaises(ValueError):
            point_counts.build([(0, 0, "unsupported", 0)])
        run_counts([[(0, 0, "park", 0)]], r"""
const [{data, count}] = fixtures;
assert.throws(() => counts.pointIndex(data.slice(0, -1)), /Invalid point count index/);
const eq = {type: "eq", field: "category", value: "park"};
const range = (low, high) => ({type: "between", field: "temperature", low, high});
for (const filter of [
  {...eq, value: "missing"}, {...eq, field: "status"},
  range(-20.1, -10.1), range(40.1, 50.1), range(0, 1),
]) assert.throws(() => count(null, filter, ogc.CATEGORIES));
for (const bounds of [[0, 0, 1], [1, 0, 0, 1], [0, 1, 1, 0], [NaN, 0, 1, 1]]) {
  assert.throws(() => count(bounds, null, ogc.CATEGORIES));
}
assert.throws(() => count([0, 0, 1, 1], eq, ogc.CATEGORIES));
assert.throws(() => counts.expectedPointCount(null, eq, ogc.CATEGORIES), /Missing point index/);
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
assert.throws(() => load("point-counts", {
  open: () => data.buffer, sha256: () => "0".repeat(64),
}), /does not match/);
""")
