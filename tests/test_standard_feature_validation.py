"""Exercise the timed base feature validators against both response dialects."""

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const fixtureHash = "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276";
const env = {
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

    def test_first_invalid_success_logs_replay_coordinates_only(self):
        self.run_js(r"""
const warnings = [];
env.LOG_FAILURES = "1";
const ctx = load("helpers", {__VU: 33, __ITER: 128, console: {warn: msg => warnings.push(msg)}});
const checks = ctx.ogcChecks({validate: () => false});
for (const status of [200, 200, 503]) {
  const r = {status, body: "private response"};
  assert.equal(checks["status is 200"](r), status === 200);
  assert.equal(checks["response matches request"](r), false);
}
assert.deepEqual(warnings, ["First invalid feature response: status=200 vu=33 iteration=128"]);
""")

    def test_qgis_may_leave_out_totals_and_nothing_else(self):
        self.run_js(r"""
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
const requests = {
  ogc: () => ogc.buildItemsUrl({offset: 100}),
  wfs: () => wfs.buildGetFeatureRequest({}),
};
for (const [protocol, build] of Object.entries(requests)) {
  const offset = protocol === "ogc" ? 100 : 0;
  function verdict(change = () => {}, headers = undefined) {
    const json = body(rows(offset, 100, protocol), 100000);
    change(json);
    return build().validate(response(json, headers));
  }
  const omit = json => { delete json.numberMatched; delete json.numberReturned; };
  for (env.SERVER of ["honua", "geoserver"]) {
    assert.equal(verdict(), true, protocol + env.SERVER);
    assert.equal(verdict(omit), false);
  }
  env.SERVER = "qgis";
  assert.equal(verdict(), true);
  assert.equal(verdict(omit), true);
  assert.equal(verdict(json => { omit(json); json.numberMatched = "unknown"; }), true);
  assert.equal(verdict(json => { json.numberMatched = 5; }), false);
  assert.equal(verdict(json => { json.numberReturned = 5; }), false);
  assert.equal(verdict(omit, {"Content-Encoding": "gzip"}), false);
  assert.equal(verdict(json => { omit(json); json.features.pop(); }), false);
  assert.equal(verdict(json => { omit(json); delete json.features[0].properties.status; }), false);
  assert.equal(verdict(json => { omit(json); delete json.features[0].id; }), false);
  assert.equal(verdict(json => { omit(json); json.features[0].properties.id = 100001; }), false);
}
const prefix = ogc.buildItemsUrl({filterSpec: {type: "prefix", field: "feature_name", prefix: "feature_9999"}});
const matches = [9999, ...Array.from({length: 10}, (_, i) => 99990 + i)].map(id => point(id));
for (const [features, ok] of [[matches, true], [matches.slice(1), false]]) {
  const json = body(features);
  delete json.numberMatched;
  assert.equal(prefix.validate(response(json)), ok);
}
""")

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
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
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
  for (const offset of [100000, 100100]) {
    const pastEnd = ogc.buildItemsUrl({offset});
    assert.equal(pastEnd.validate(response(body([], 100000))), true);
    assert.equal(pastEnd.validate(response(body([], 0))), false);
    assert.equal(pastEnd.validate(response(body(rows(0, 1), 100000))), false);
  }
  assert.equal(ogc.buildItemsUrl({offset: 99999}).validate(response(body([], 100000))), false);
}
delete env.HONUA_NUMBER_MATCHED_POLICY;
const page = ogc.buildItemsUrl({offset: 10, limit: 7});
assert.equal(page.validate(response({type: "FeatureCollection", features: rows(10, 7)})), true);
assert.equal(page.validate(response({type: "FeatureCollection", features: rows(10, 1)})), false);
""")

    def test_custom_point_counts_preserve_exact_page_and_property_validation(self):
        self.run_js(r"""
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const [population, offset, prefixCount] of [[50000, 100, 11111], [150000, 100000, 61112]]) {
    const page = ogc.buildItemsUrl({offset}).validate;
    const full = body(rows(offset), population);
    assert.equal(page(response(full)), true);
    assert.equal(page(response({...full, numberMatched: "unknown"})), false);
    assert.equal(page(response({...full, totalFeatures: population + 1})), false);
    assert.equal(page(response(body(rows(offset, 99), population))), false);
    assert.equal(page(response(body(rows(offset + 1), population))), false);
    delete full.features[0].properties.description;
    assert.equal(page(response(full)), false);

    const tail = ogc.buildItemsUrl({offset: population - 2}).validate;
    assert.equal(tail(response(body(rows(population - 2, 2), population))), true);
    assert.equal(tail(response(body(rows(population - 2, 1), population))), false);
    const end = ogc.buildItemsUrl({offset: population}).validate;
    assert.equal(end(response(body([], population))), true);
    assert.equal(end(response(body([], 0))), false);

    const base = wfs.buildGetFeatureRequest({limit: 1}).validate;
    assert.equal(base(response(body([point(population, "wfs")], population))), true);
    assert.equal(base(response(body([point(population + 1, "wfs")], population))), false);
    const prefix = wfs.buildFilteredGetFeatureRequest({
      filterSpec: {type: "prefix", field: "feature_name", prefix: "feature_1"}, limit: 1,
    }).validate;
    assert.equal(prefix(response(body([point(1, "wfs")], prefixCount))), true);
    assert.equal(prefix(response(body([point(2, "wfs")], prefixCount))), false);
  }
}
env.HONUA_NUMBER_MATCHED_POLICY = "Unknown";
const page = ogc.buildItemsUrl({offset: 100000}).validate;
const unknown = features => response({type: "FeatureCollection", features, numberMatched: "unknown"});
assert.equal(page(unknown(rows(100000))), true);
assert.equal(page(unknown(rows(100000, 99))), false);
assert.equal(page(unknown([])), false);
assert.equal(ogc.buildItemsUrl({offset: 100}).validate(response(body(rows(100), 50000))), true);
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
  const outcome = load("response-outcome", {
    Counter: Metric, Gauge: Metric, Rate: Metric, Trend: Metric, isExplicitError: load("explicit-errors").isExplicitError,
    durationToSeconds: load("duration-helpers").durationToSeconds,
  });
  const page = load("pagination", {
    outcomeThresholds: outcome.outcomeThresholds, recordOutcome: outcome.recordOutcome, startRequest: outcome.startRequest,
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

    def test_filter_predicates(self):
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
  }
}
""")

    def test_pinned_prefix_totals_and_id_bounds(self):
        self.run_js(r"""
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const [protocol, build] of [["ogc", ogc.buildItemsUrl], ["wfs", wfs.buildFilteredGetFeatureRequest]]) {
    const request = filterSpec => build({ filterSpec, limit: 1 });
    const prefix = digits => request({type: "prefix", field: "feature_name", prefix: "feature_" + digits});
    assert.equal(prefix(0).validate(response(body([]))), true);
    assert.equal(prefix(999).validate(response(body([]))), false);
    assert.equal(prefix(999).validate(response(body([point(999, protocol)], 111))), true);
    assert.equal(prefix(999).validate(response(body([point(998, protocol)], 111))), false);
    assert.equal(prefix(1).validate(response(body([point(100000, protocol)], 11112))), true);
    assert.equal(prefix(1).validate(response(body([point(100001, protocol)], 11112))), false);
  }
}
""")

    def test_pinned_filter_totals_must_match_the_normalized_request_exactly(self):
        self.run_js(r"""
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
ogc.expectedPointCount = (bounds, filter, categories) => {
  assert.equal(bounds, null);
  assert.equal(categories, ogc.CATEGORIES);
  if (filter.type === "eq") {
    assert.equal(filter.field, "category");
    assert.equal(filter.value, "park");
    return 9977;
  }
  assert.equal(filter.type, "between");
  assert.equal(filter.field, "temperature");
  assert.equal(filter.low, 25);
  assert.equal(filter.high, 35);
  return 15632;
};
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  for (const [protocol, build] of [["ogc", ogc.buildItemsUrl], ["wfs", wfs.buildFilteredGetFeatureRequest]]) {
    const item = point(10, protocol);
    item.properties.category = "park";
    item.properties.temperature = 30;
    for (const [filterSpec, exact] of [
      [{type: "eq", field: "category", value: "park"}, 9977],
      [{type: "between", field: "temperature", low: 24.96, high: 34.96}, 15632],
    ]) {
      const req = build({ filterSpec, limit: 1 });
      assert.equal(req.validate(response(body([]))), false);
      for (const wrong of [exact - 1, exact + 1, 100000]) {
        assert.equal(req.validate(response(body([item], wrong))), false);
      }
      assert.equal(req.validate(response(body([item], exact))), true);
      assert.equal(build({ filterSpec }).validate(response(body([item], exact))), false);
    }
    const prefix = build({ filterSpec: {type: "prefix", field: "feature_name", prefix: "feature_1"}, limit: 1 });
    assert.equal(prefix.validate(response(body([item], 11112))), true);
    assert.equal(prefix.validate(response(body([item], 11111))), false);
  }
}
""")

    def test_fixture_index_is_only_used_on_pinned_exact_requests(self):
        self.run_js(r"""
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
ogc.expectedPointCount = () => assert.fail("unexpected fixture lookup");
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
env.HONUA_WFS_NUMBER_MATCHED_POLICY = "Unknown";
assert.equal(wfs.buildFilteredGetFeatureRequest({filterSpec}).validate(response(body([]))), true);
env.HONUA_NUMBER_MATCHED_POLICY = "Exact";
assert.equal(ogc.buildItemsUrl({ offset: 100 }).validate(response(body(rows(100), 100000))), true);
env.GEOBENCH_POINT_FIXTURE_SHA256 = "0".repeat(64);
assert.equal(acceptsEmpty(), true);
delete env.GEOBENCH_POINT_FIXTURE_SHA256;
assert.equal(acceptsEmpty(), true);
""")

    def test_pinned_bbox_totals_reject_short_ogc_and_anchor_only_wfs_responses(self):
        self.run_js(r"""
env.GEOBENCH_POINT_FIXTURE_SHA256 = fixtureHash;
const tokyo = "139.64,35.64,139.74,35.74";
const empty = "139.69,35.69,139.79,35.79";
const small = "72.42699,-5.51242,72.52699,-5.41242";
const medium = "69.97699,-7.96242,74.97699,-2.96242";
const large = "57.47699,-20.46242,87.47699,9.53758";
const counts = new Map([[tokyo, 4], [empty, 0], [small, 1], [medium, 22], [large, 752]]);
ogc.expectedPointCount = (bounds, filter) => {
  assert.equal(filter, null);
  assert.ok(counts.has(bounds.join(",")), "expected longitude-latitude bounds for both protocols");
  return counts.get(bounds.join(","));
};
for (const server of ["honua", "geoserver"]) {
  env.SERVER = server;
  const valid = bbox => ogc.buildItemsUrl({bbox}).validate;
  const four = [33236, 33308, 39615, 63777].map(id => point(id, "ogc", [139.7, 35.7]));
  assert.equal(valid(tokyo)(response(body(four))), true);
  assert.equal(valid(tokyo)(response(body([]))), false);
  assert.equal(valid(tokyo)(response(body(four.slice(1)))), false);
  assert.equal(valid(empty)(response(body([]))), true);
  assert.equal(valid(empty)(response(body(four))), false);

  const wfsValid = bbox => wfs.buildGetFeatureRequest({bbox}).validate;
  const anchor = point(1, "wfs", [72.47699, -5.462423]);
  const other = Array.from({length: 100}, (_, i) => point(i + 100, "wfs", [72.47, -5.46]));
  assert.equal(wfsValid(small)(response(body([anchor]))), true);
  for (const bbox of [medium, large]) {
    assert.equal(wfsValid(bbox)(response(body([anchor]))), false);
  }
  assert.equal(wfsValid(medium)(response(body([anchor, ...other.slice(0, 21)]))), true);
  assert.equal(wfsValid(medium)(response(body(other.slice(0, 22)))), false);
  // Both unsorted, truncated pages are valid even if the anchor isn't selected.
  assert.equal(wfsValid(large)(response(body(other, 752))), true);
  assert.equal(wfsValid(large)(response(body([anchor, ...other.slice(1)], 752))), true);
  assert.equal(wfsValid(large)(response(body(other, 751))), false);
  assert.equal(wfsValid(large)(response(body(other, 753))), false);
}
""")
