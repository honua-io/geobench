"""Exercise the timed base feature validators against both response dialects."""

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const env = {
  GEOBENCH_POINT_FIXTURE_SHA256: "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276",
  HONUA_NUMBER_MATCHED_POLICY: "Exact",
  HONUA_WFS_NUMBER_MATCHED_POLICY: "Exact",
};
function load(name, imports = {}) {
  const context = { __ENV: env, ...imports };
  const source = fs.readFileSync("src/tests/" + name + ".js", "utf8")
    .replace(/^import [^;]*;/gm, "").replace(/export (var|function) /g, "$1 ");
  vm.runInNewContext(source, context, { filename: name + ".js" });
  return context;
}
const random = load("deterministic");
const ogc = load("helpers", random);
const wfs = load("wfs-helpers", { ...random, pointCollectionValidator: ogc.pointCollectionValidator });
function point(id, protocol = "ogc", coords = [1, 2]) {
  return {
    type: "Feature",
    id: env.SERVER === "geoserver" ? "bench_points." + id :
      (protocol === "wfs" ? "default.bench_points." + id : id),
    geometry: { type: "Point", coordinates: coords },
    properties: {
      id, feature_name: "feature_" + id, category: "road", country_code: "US",
      status: "active", population: 100, priority: 1, temperature: 12.3,
      description: "test", created_at: "2025-01-01T00:00:00Z", updated_at: "2025-01-02T00:00:00Z",
    },
  };
}
function body(features, matched = features.length) {
  const json = { type: "FeatureCollection", features, numberMatched: matched, numberReturned: features.length };
  if (env.SERVER === "geoserver") json.totalFeatures = matched;
  return json;
}
function response(json, headers) {
  return { status: 200, json: () => json, headers, timings: { duration: 1 } };
}
function rows(offset, length = 100, protocol = "ogc") {
  return Array.from({length}, (_, i) => point(offset + i + 1, protocol));
}
"""


class StandardFeatureValidationTests(unittest.TestCase):
    def run_js(self, script):
        subprocess.run(["node", "--input-type=module", "-e", HARNESS + script], cwd=ROOT, check=True)

    def test_both_protocols_require_valid_payload_and_consistent_metadata(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const [protocol, request, checks] of [
    ["ogc", ogc.buildItemsUrl({bbox: "0,1,2,3"}), ogc.ogcChecks],
    ["wfs", wfs.buildGetFeatureRequest({bbox: "0,1,2,3"}), wfs.wfsChecks],
  ]) {
    const validate = checks(request)["response matches request"];
    const valid = body([point(10, protocol)]);
    assert.equal(validate(response(valid)), true);
    assert.equal(validate(response(valid, { "Content-Encoding": "Identity" })), true);
    assert.equal(validate(response(valid, { "Content-Encoding": "gzip" })), false);
    assert.equal(validate(response(body([]))), true);
    assert.equal(validate(null), false);
    assert.equal(validate({ json() { throw Error("error page"); } }), false);
    assert.equal(checks({})["response matches request"](response(valid)), false);
    for (const bad of [
      null, [], {}, { ...valid, type: undefined }, { ...valid, error: {} }, { ...valid, exceptions: [] },
      { ...valid, features: null }, { ...valid, features: {} }, body([null]), body([{}]),
      { ...valid, numberMatched: undefined }, { ...valid, numberMatched: "unknown" },
      { ...valid, numberMatched: "1" }, { ...valid, numberMatched: 1.5 }, { ...valid, numberMatched: -1 },
      { ...valid, numberReturned: 0 }, { ...valid, numberReturned: undefined }, { ...valid, totalFeatures: 2 },
      { ...valid, totalFeatures: "unknown" },
      body([point(10, protocol)], 2), body([point(10, protocol), point(10, protocol)]),
      body(rows(10, 101, protocol)),
    ]) assert.equal(validate(response(bad)), false);
    for (const corrupt of [
      f => f.type = "Point", f => f.geometry.type = "LineString",
      f => f.geometry.coordinates = ["1", 2], f => f.geometry.coordinates = [2, 1, 0],
      f => f.geometry.coordinates = [NaN, 2], f => f.geometry.coordinates = [3, 2],
      f => f.properties = [], f => delete f.properties.description, f => f.properties.priority = "1",
      f => f.properties.extra = 0,
      f => f.properties.feature_name = "feature_11", f => f.properties.id = "10foo",
      f => f.id = "unrelated.10", f => f.id = 11, f => delete f.id,
    ]) {
      const f = point(10, protocol);
      corrupt(f);
      assert.equal(validate(response(body([f]))), false, String(corrupt));
    }
  }
}
""")

    def test_pagination_requires_the_entire_ordered_window(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const offset of [0, 100, 10000, 90000, 17, 99998]) {
    const request = ogc.buildItemsUrl({offset});
    const query = new URL(request.url).searchParams;
    assert.equal(query.get("sortby"), "id");
    assert.equal(query.get("limit"), "100");
    assert.equal(query.get(server === "honua" ? "offset" : "startIndex"), offset ? String(offset) : null);
    const full = rows(offset, Math.min(100, 100000 - offset));
    assert.equal(request.validate(response(body(full, 100000))), true);
    for (const malformed of [[], full.slice(1), full.slice(0, -1), full.slice().reverse(),
                             rows(offset + 1, full.length), rows(offset, full.length + 1)]) {
      assert.equal(request.validate(response(body(malformed, 100000))), false);
    }
    const short = full.slice(0, -1);
    assert.equal(request.validate(response(body(short, offset + short.length))), false);
  }
  assert.equal(ogc.buildItemsUrl({offset: 100000}).validate(response(body([], 100000))), false);
}
delete env.HONUA_NUMBER_MATCHED_POLICY;
const page = ogc.buildItemsUrl({offset: 10, limit: 7});
assert.equal(page.validate(response({type: "FeatureCollection", features: rows(10, 7)})), true);
assert.equal(page.validate(response({type: "FeatureCollection", features: rows(10, 1)})), false);
""")

    def test_pagination_warmup_and_measurement_use_configured_row_offsets(self):
        self.run_js(r"""
const planned = [0, 17, 99998];
Object.assign(env, {
  PAGINATION_SHALLOW_OFFSET: "0", PAGINATION_MEDIUM_OFFSET: "17", PAGINATION_DEEP_OFFSET: "99998",
});
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  const observed = [];
  const errors = [];
  function Metric(name) {
    this.add = value => { if (name === "errors") errors.push(value); };
  }
  const page = load("pagination", {
    Rate: Metric, Trend: Metric, isolatedSchedule: scenarios => scenarios, RESULT_LIMIT: ogc.RESULT_LIMIT,
    buildItemsUrl: ogc.buildItemsUrl, ogcChecks: ogc.ogcChecks,
    check: (res, checks) => Object.values(checks).every(fn => fn(res)),
    http: {get(url, options) {
      const query = new URL(url).searchParams;
      assert.equal(options.headers["Accept-Encoding"], "identity");
      assert.equal(options.responseType, "text");
      const offset = Number(query.get(server === "honua" ? "offset" : "startIndex"));
      observed.push(offset);
      return response(body(rows(offset, Math.min(100, 100000 - offset)), 100000));
    }},
  });
  page.warmupPagination();
  page.shallowPage();
  page.mediumPage();
  page.deepPage();
  assert.deepEqual(observed, [...planned, ...planned]);
  assert.deepEqual(errors, Array(6).fill(false));
  for (const invalid of ["-1", "12junk", "1.5", "9007199254740992"]) {
    env.PAGINATION_DEEP_OFFSET = invalid;
    assert.throws(() => load("pagination", { Rate: Metric, Trend: Metric, RESULT_LIMIT: 100 }),
                  /Invalid PAGINATION_DEEP_OFFSET/);
  }
  env.PAGINATION_DEEP_OFFSET = "99998";
}
""")

    def test_wfs_anchors_unordered_truncation_and_unknown_count_policy(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  const request = wfs.buildGetFeatureRequest({bbox: "72.4,-5.5,72.5,-5.4"});
  const query = new URL(request.url).searchParams;
  assert.equal(query.get("BBOX"), server === "honua" ? "-5.5,72.4,-5.4,72.5" : "72.4,-5.5,72.5,-5.4,EPSG:4326");
  assert.equal(query.get("COUNT"), "100");
  const anchor = point(1, "wfs", [72.47699, -5.462423]);
  assert.equal(request.validate(response(body([anchor]))), true);
  assert.equal(request.validate(response(body([]))), false);
  assert.equal(request.validate(response(body([point(1, "wfs", [72.47, -5.46])]))), false);
  const other = point(6, "wfs", [72.47, -5.46]);
  assert.equal(request.validate(response(body([other]))), false);
  const truncated = wfs.buildGetFeatureRequest({bbox: "72.4,-5.5,72.5,-5.4", limit: 1});
  assert.equal(truncated.validate(response(body([other], 2))), true);
  assert.equal(truncated.validate(response(body([other], 1))), false);
  const base = wfs.buildGetFeatureRequest();
  assert.equal(base.validate(response(body(rows(100, 100, "wfs"), 100000))), true);
  assert.equal(base.validate(response(body(rows(100, 1, "wfs"), 1))), false);
}
env.HONUA_WFS_NUMBER_MATCHED_POLICY = "Unknown";
const base = wfs.buildGetFeatureRequest({limit: 1});
const valid = { type: "FeatureCollection", features: [point(10, "wfs")], numberMatched: "unknown" };
assert.equal(base.validate(response(valid, {"Content-Encoding": "gzip"})), true);
assert.equal(base.validate(response({...valid, numberMatched: undefined})), true);
assert.equal(base.validate(response({...valid, numberReturned: 0})), false);
assert.equal(base.validate(response({...valid, numberMatched: -1})), false);
""")

    def test_filter_predicates_and_fixture_prefix_totals(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const [protocol, build] of [["ogc", ogc.buildItemsUrl], ["wfs", wfs.buildFilteredGetFeatureRequest]]) {
    const request = filterSpec => build({ filterSpec, limit: 1 });
    const eq = request({type: "eq", field: "category", value: "road"});
    const range = request({type: "between", field: "temperature", low: 12.32, high: 13});
    const item = point(10, protocol);
    assert.equal(eq.validate(response(body([item], 9819))), true);
    assert.equal(range.validate(response(body([item], 200))), true);
    item.properties.category = "park";
    item.properties.temperature = 12.29;
    assert.equal(eq.validate(response(body([item], 9819))), false);
    assert.equal(range.validate(response(body([item], 200))), false);
    const prefix = digits => request({type: "prefix", field: "feature_name", prefix: "feature_" + digits});
    assert.equal(prefix(0).validate(response(body([]))), true);
    assert.equal(prefix(999).validate(response(body([]))), false);
    assert.equal(prefix(999).validate(response(body([point(999, protocol)], 111))), true);
    assert.equal(prefix(999).validate(response(body([point(998, protocol)], 111))), false);
    assert.equal(prefix(1).validate(response(body([point(100000, protocol)], 11112))), true);
  }
}
""")

    def test_pinned_fixture_minimums_for_default_filters_only(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const [protocol, build] of [["ogc", ogc.buildItemsUrl], ["wfs", wfs.buildFilteredGetFeatureRequest]]) {
    const item = point(10, protocol);
    function checkMinimum(filterSpec, minimum) {
      const req = build({ filterSpec, limit: 1 });
      assert.equal(req.validate(response(body([]))), false);
      assert.equal(req.validate(response(body([item], minimum - 1))), false);
      assert.equal(req.validate(response(body([item], minimum))), true);
      assert.equal(build({ filterSpec }).validate(response(body([item], minimum))), false);
    }
    for (const value of ogc.CATEGORIES) {
      item.properties.category = value;
      checkMinimum({type: "eq", field: "category", value}, 9819);
    }
    for (const low of [-20, -9.2, 0, 25.3, 40]) {
      item.properties.temperature = low + 5;
      checkMinimum({type: "between", field: "temperature", low, high: low + 10}, 1620);
    }
    for (const filterSpec of [
      {type: "eq", field: "category", value: "custom"},
      {type: "eq", field: "status", value: "road"},
      {type: "between", field: "temperature", low: 0, high: 1},
      {type: "between", field: "temperature", low: 40.1, high: 50.1},
    ]) assert.equal(build({ filterSpec }).validate(response(body([]))), true);
  }
}
const filterSpec = {type: "eq", field: "category", value: "road"};
const acceptsEmpty = () => ogc.buildItemsUrl({ filterSpec }).validate(response(body([])));
env.SERVER = "qgis";
assert.equal(acceptsEmpty(), true);
env.SERVER = "honua";
env.COLLECTION = "custom";
const custom = load("helpers", random);
assert.equal(custom.buildItemsUrl({ filterSpec }).validate(response(body([]))), true);
delete env.COLLECTION;
env.HONUA_NUMBER_MATCHED_POLICY = "Unknown";
assert.equal(acceptsEmpty(), true);
env.HONUA_NUMBER_MATCHED_POLICY = "Exact";
env.GEOBENCH_POINT_FIXTURE_SHA256 = "0".repeat(64);
assert.equal(acceptsEmpty(), true);
delete env.GEOBENCH_POINT_FIXTURE_SHA256;
assert.equal(acceptsEmpty(), true);
""")

    def test_pinned_fixture_windows_must_contain_an_entire_verified_quadrant(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const {lon, lat} of ogc.HOTSPOTS) {
    for (const sx of [-1, 1]) for (const sy of [-1, 1]) {
      const x = lon + sx * 2.5, y = lat + sy * 2.5;
      const bbox = [Math.min(lon, x), Math.min(lat, y), Math.max(lon, x), Math.max(lat, y)].join(",");
      const req = ogc.buildItemsUrl({bbox, limit: 1});
      const item = point(10, "ogc", [lon + sx, lat + sy]);
      assert.equal(req.validate(response(body([]))), false);
      assert.equal(req.validate(response(body([item], 1822))), false);
      assert.equal(req.validate(response(body([item], 1823))), true);
    }
    for (const coords of [
      [lon - 0.05, lat - 0.05, lon + 0.05, lat + 0.05],
      [lon, lat, lon + 5, lat + 2.498],
      [lon + 0.001, lat, lon + 5, lat + 5],
    ]) assert.equal(ogc.buildItemsUrl({bbox: coords.join(",")}).validate(response(body([]))), true);
    const bbox = [lon - 2.5, lat - 2.5, lon + 2.5, lat + 2.5].join(",");
    const filterSpec = {type: "eq", field: "category", value: "road"};
    assert.equal(ogc.buildItemsUrl({bbox, filterSpec}).validate(response(body([]))), true);
  }
}
""")
