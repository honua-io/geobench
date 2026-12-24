import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from feature_contract import CORPORA, oracle, protocol_corpus, request_url
from feature_runtime import db_fingerprint_sql
from feature_sql_evidence import validate_source_trace


def load_module(rel_path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GeoBench9795Tests(unittest.TestCase):
    def test_complex_generator_is_deterministic_and_covers_polygons_lines_multipolygons(self):
        gen = load_module("data/complex/generate.py", "complex_gen")
        self.assertGreaterEqual(sum(gen.PRESETS["medium"].values()), 1_000_000)
        self.assertGreaterEqual(sum(gen.PRESETS["large"].values()), 5_000_000)
        with tempfile.TemporaryDirectory() as temp:
            p1 = Path(temp) / "a.sql"
            p2 = Path(temp) / "b.sql"
            stats = gen.generate(str(p1), parcels=10, roads=5, boundaries=3, parcel_vertices=128, road_vertices=100, boundary_vertices=64)
            gen.generate(str(p2), parcels=10, roads=5, boundaries=3, parcel_vertices=128, road_vertices=100, boundary_vertices=64)
            self.assertEqual(18, stats["total"])
            self.assertEqual(
                hashlib.sha256(p1.read_bytes()).hexdigest(),
                hashlib.sha256(p2.read_bytes()).hexdigest(),
            )
            sql_text = p1.read_text()
            for marker in (
                "CREATE TABLE bench_parcels",
                "GEOMETRY(Polygon, 4326)",
                "CREATE TABLE bench_roads",
                "GEOMETRY(LineString, 4326)",
                "CREATE TABLE bench_admin_boundaries",
                "GEOMETRY(MultiPolygon, 4326)",
                "SRID=4326;POLYGON((",
                "SRID=4326;LINESTRING(",
                "SRID=4326;MULTIPOLYGON(((",
                "CREATE INDEX idx_bench_parcels_geom",
                "ANALYZE bench_admin_boundaries;",
            ):
                self.assertIn(marker, sql_text)

    def test_corpus_v2_oracle_and_urls_support_complex_tables_reprojection_predicates_and_limit_1000(self):
        corpus = json.loads((ROOT / CORPORA["v2"]).read_text())
        statements = []

        def fake_sql(stmt):
            statements.append(stmt)
            return {"features": [], "matched": 0}

        result = oracle(corpus, fake_sql)
        self.assertEqual(len(corpus["requests"]), len(result["requests"]))
        by_id = {req["id"]: (req, stmt) for req, stmt in zip(result["requests"], statements)}

        self.assertIn("FROM public.bench_parcels", by_id["parcel-page-1000"][1])
        self.assertIn("LIMIT 1000 OFFSET 0", by_id["parcel-page-1000"][1])
        self.assertIn("FROM public.bench_roads", by_id["road-bbox-medium"][1])
        self.assertIn("FROM public.bench_admin_boundaries", by_id["boundary-bbox-large"][1])
        self.assertIn("ST_AsGeoJSON(ST_Transform(geom,3857),3)", by_id["reproject-3857"][1])
        self.assertIn("ST_Transform(ST_MakeEnvelope(", by_id["reproject-bbox-3857-to-4326"][1])
        self.assertIn("ST_GeomFromText('POLYGON(", by_id["polygon-intersects"][1])
        self.assertIn("ST_DWithin(geom,ST_SetSRID(ST_MakePoint(", by_id["buffer-distance"][1])

        # OGC & GSR URL generation
        ogc_reproj = request_url("honua", "ogc", by_id["reproject-3857"][0], "http://honua:8080", corpus=corpus)
        qs = parse_qs(urlsplit(ogc_reproj).query)
        self.assertEqual(["http://www.opengis.net/def/crs/EPSG/0/3857"], qs["crs"])
        self.assertIn("/collections/2/items", ogc_reproj)

        ogc_poly = request_url("geoserver", "ogc", by_id["polygon-intersects"][0], "http://geoserver:8080", corpus=corpus)
        self.assertIn("S_INTERSECTS", parse_qs(urlsplit(ogc_poly).query)["filter"][0])

        ogc_buf = request_url("honua", "ogc", by_id["buffer-distance"][0], "http://honua:8080", corpus=corpus)
        self.assertEqual(
            "ST_Distance(geom,CAST('SRID=4326;POINT(139.69 35.69)','GEOMETRY')) <= 0.25",
            parse_qs(urlsplit(ogc_buf).query)["filter"][0],
        )
        gs_buf = request_url("geoserver", "ogc", by_id["buffer-distance"][0], "http://geoserver:8080", corpus=corpus)
        self.assertEqual(
            "distance(geom,POINT(139.69 35.69)) <= 0.25", parse_qs(urlsplit(gs_buf).query)["filter"][0],
        )
        self.assertIn("/collections/3/items", ogc_buf)
        for url in (ogc_buf, gs_buf):
            self.assertEqual(["139.44,35.44,139.94,35.94"], parse_qs(urlsplit(url).query)["bbox"])

        # The GSR oracle uses the same metre radius as both REST requests.
        gsr_corpus = protocol_corpus(corpus, "gsr")
        statements = []
        expected = oracle(gsr_corpus, statements.append)
        buf, query = next((r, sql) for r, sql in zip(expected["requests"], statements)
                          if r["id"] == "buffer-distance")
        self.assertIn("ST_DWithin(geom::geography,ST_SetSRID(ST_MakePoint(139.69,35.69),4326)::geography,25000.0)", query)
        self.assertEqual(by_id["buffer-distance"][0]["spatial_predicate"]["distance_deg"], 0.25)
        for server in ("honua", "geoserver"):
            url = request_url(server, "gsr", buf, "http://sut", corpus=gsr_corpus)
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(["esriSRUnit_Meter"], query["units"])
            self.assertEqual(25000, float(query["distance"][0]))
            with self.assertRaisesRegex(ValueError, "linear distance"):
                request_url(server, "gsr", by_id["buffer-distance"][0], "http://sut", corpus=corpus)
        buf["spatial_predicate"]["distance_deg"] = 0.25
        with self.assertRaisesRegex(ValueError, "exactly one"):
            oracle(gsr_corpus, statements.append)

        gsr_reproj = request_url("honua", "gsr", by_id["reproject-bbox-3857-to-4326"][0], "http://honua:8080", corpus=corpus)
        gsr_qs = parse_qs(urlsplit(gsr_reproj).query)
        self.assertEqual(["3857"], gsr_qs["inSR"])
        self.assertEqual(["4326"], gsr_qs["outSR"])

        gsr_poly = request_url("honua", "gsr", by_id["polygon-intersects"][0], "http://honua:8080", corpus=corpus)
        self.assertEqual(["esriGeometryPolygon"], parse_qs(urlsplit(gsr_poly).query)["geometryType"])

        # Reject unsafe WKT and unknown tables
        with self.assertRaises(ValueError):
            oracle({"limit": 10, "fields": [], "requests": [{"id": "bad", "table": "evil_table"}]}, fake_sql)
        with self.assertRaises(ValueError):
            oracle({"limit": 10, "fields": [], "requests": [
                {"id": "bad", "spatial_predicate": {"type": "polygon_intersects", "wkt": "POLYGON((0 0)); DROP TABLE x"}}
            ]}, fake_sql)

    def test_wms_raster_corpus_urls_and_campaign_script(self):
        corpus = json.loads((ROOT / CORPORA["raster"]).read_text())
        by_id = {req["id"]: req for req in corpus["requests"]}
        for server, path, layer in (
            ("honua", "/ogc/services/default/wms", "default:bench_points"),
            ("geoserver", "/geoserver/wms", "geobench:bench_points"),
        ):
            for key in ("wms-getmap-small", "wms-reprojection-small", "wms-getfeatureinfo-small"):
                with self.subTest(server=server, key=key):
                    request = by_id[key]
                    url = urlsplit(request_url(server, "wms", request, "http://unit", corpus=corpus))
                    self.assertEqual(path, url.path)
                    query = parse_qs(url.query)
                    self.assertEqual([layer], query["LAYERS"])
                    self.assertEqual([request["operation"]], query["REQUEST"])
                    self.assertEqual([request["crs"]], query["CRS"])
                    if request["operation"] == "GetFeatureInfo":
                        self.assertEqual([layer], query["QUERY_LAYERS"])
                        self.assertEqual(["application/json"], query["INFO_FORMAT"])

    def test_runner_forwards_wms_overrides_to_k6(self):
        runner = (ROOT / "scripts/run-benchmark.sh").read_text()
        # Exercise the flag builder without starting or tearing down a Compose stack.
        start = runner.index("build_k6_env_flags() {")
        build_flags = runner[start:runner.index("\n}", start) + 2]
        env = {"QGIS_MAP_PATH": "/maps/test project.qgs"}
        for name in ("HONUA", "GEOSERVER", "QGIS"):
            env[f"{name}_WMS_LAYER"] = f"{name}:a & b"
            env[f"{name}_WMS_PATH"] = f"/custom/{name}/wms"
        for suite in ("wms-getmap", "wms-reprojection", "wms-filtered", "wms-getfeatureinfo", "wmts"):
            result = subprocess.run(["bash", "-c", build_flags + "\nbuild_k6_env_flags " + suite],
                                    env=env, text=True, check=True, capture_output=True)
            flags = result.stdout.splitlines()
            if suite == "wmts":
                self.assertEqual([], flags)
            else:
                self.assertEqual(["--env"] * len(env), flags[::2])
                self.assertEqual(env, dict(flag.split("=", 1) for flag in flags[1::2]))

    def test_feature_validation_supports_complex_geometries_reprojection_and_omit_count(self):
        subprocess.run(["node", "--input-type=module", "-e", r"""
import fs from 'node:fs';
import assert from 'node:assert/strict';

const src = fs.readFileSync('src/tests/feature-validation.js');
const {validateFeatureResponse: validate} = await import('data:text/javascript;base64,' + src.toString('base64'));

// Polygon with reversed ring winding (RFC 7946 normalization)
const ring = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]];
const reversedRing = [...ring].reverse();
const polyExpected = {features: [{id: 10, category: 'residential', geometry: {type: 'Polygon', coordinates: [ring]}}], matched: 1};
const polyPayload = {
  type: 'FeatureCollection',
  numberMatched: 1,
  features: [{type: 'Feature', id: 'bench_parcels.10', properties: {category: 'residential'}, geometry: {type: 'Polygon', coordinates: [reversedRing]}}],
};
assert.equal(validate(polyPayload, polyExpected, 'ogc', ['category']), null);

// LineString in EPSG:3857
const lineExpected = {features: [{id: 5, geometry: {type: 'LineString', coordinates: [[15500000.0, 4250000.0], [15500100.0, 4250100.0]]}}], matched: 1};
const linePayload = {
  type: 'FeatureCollection',
  numberMatched: 1,
  crs: {properties: {name: 'http://www.opengis.net/def/crs/EPSG/0/3857'}},
  features: [{type: 'Feature', id: 'bench_roads.5', properties: {}, geometry: {type: 'LineString', coordinates: [[15500000.005, 4250000.004], [15500100.0, 4250100.0]]}}],
};
assert.equal(validate(linePayload, lineExpected, 'ogc', [], {outputCrs: 'EPSG:3857'}), null);

// MultiPolygon in GSR
const mpExpected = {features: [{id: 2, geometry: {type: 'MultiPolygon', coordinates: [[ring]]}}], matched: 1};
const mpGsr = {spatialReference: {wkid: 4326}, features: [{attributes: {id: 2}, geometry: {rings: [reversedRing]}}]};
assert.equal(validate(mpGsr, mpExpected, 'gsr', []), null);

// OmitWhenExpensive mode allows omitted numberMatched, but still rejects wrong numberMatched if present
const omitted = {type: 'FeatureCollection', features: polyPayload.features};
assert.ok(validate(omitted, polyExpected, 'ogc', ['category'], {requireExactCount: true}));
assert.equal(validate(omitted, polyExpected, 'ogc', ['category'], {requireExactCount: false}), null);
assert.ok(validate({...omitted, numberMatched: 99}, polyExpected, 'ogc', ['category'], {requireExactCount: false}));
"""], cwd=ROOT, check=True)

    def test_honua_wcs_wmts_mvt_pbf_cog_and_rbac_helpers_in_node(self):
        subprocess.run(["node", "--input-type=module", "-e", r"""
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';

function evalModule(path, env = {}, extra = {}) {
  let code = fs.readFileSync(path, 'utf8')
    .replace(/^import\s+[\s\S]*?from\s+["'][^"']+["'];?\s*$/gm, '')
    .replaceAll('export function ', 'function ')
    .replaceAll('export var ', 'var ')
    .replaceAll('export const ', 'const ');
  const ctx = {
    __ENV: env,
    encodeURIComponent,
    console,
    Math,
    Number,
    String,
    Array,
    Object,
    JSON,
    Uint8Array,
    ArrayBuffer,
    ...extra,
  };
  vm.runInNewContext(code, ctx);
  return ctx;
}

// WMS targets used by GetMap, reprojection, GetFeatureInfo and filtered maps.
for (const [server, path, layer] of [
  ['honua', '/ogc/services/default/wms', 'default:bench_points'],
  ['geoserver', '/geoserver/wms', 'geobench:bench_points'],
  ['qgis', '/ows/', 'bench_points'],
]) {
  const name = server === 'honua' ? 'honua_wms' : server;
  const prefix = server.toUpperCase();
  for (const custom of [false, true]) {
    const env = custom ? {
      [prefix + '_WMS_LAYER']: 'custom:a & b',
      [prefix + '_WMS_PATH']: '/custom/wms',
      QGIS_MAP_PATH: '/maps/test project.qgs',
    } : {};
    const raster = evalModule('src/tests/raster-helpers.js', env);
    const filtered = evalModule('src/tests/wms-helpers.js', env);
    const params = {bbox: '1,2,3,4', width: 256, height: 256, filterSpec: {type: 'eq', field: 'category', value: 'park'}};
    const requests = [
      raster.buildMapRequest(name, params),
      raster.buildMapRequest(name, {...params, crs: 'EPSG:3857'}),
      raster.buildGetFeatureInfoRequest(name, params),
    ];
    if (server !== 'qgis') requests.push(filtered.buildWmsFilteredMapRequest(server, params));
    for (const req of requests) {
      const url = new URL(req.url);
      assert.equal(url.pathname, custom ? '/custom/wms' : path);
      const query = url.searchParams;
      assert.equal(query.get('LAYERS'), custom ? 'custom:a & b' : layer);
      if (query.get('REQUEST') === 'GetFeatureInfo') assert.equal(query.get('QUERY_LAYERS'), query.get('LAYERS'));
      if (server === 'qgis') assert.equal(query.get('MAP'), env.QGIS_MAP_PATH || '/etc/qgisserver/geobench.qgs');
    }
  }
}

for (const server of ['honua', 'geoserver']) {
  const xml = evalModule('src/tests/wms-helpers.js', {});
  const cql = evalModule('src/tests/wms-helpers.js', {WMS_FILTERED_ENCODING: 'cql'});
  const bad = evalModule('src/tests/wms-helpers.js', {WMS_FILTERED_ENCODING: 'bad'});
  for (const [filterSpec, expected] of [
    [{type: 'eq', field: 'category', value: "O'Connor"}, "category = 'O''Connor'"],
    [{type: 'between', field: 'temperature', low: -2.5, high: 7.5}, "temperature BETWEEN -2.5 AND 7.5"],
    [{type: 'prefix', field: 'feature_name', prefix: 'feature_548'}, "feature_name LIKE 'feature_548%'"],
  ]) {
    const params = {bbox: '1,2,3,4', width: 256, height: 256, filterSpec};
    const query = ctx => new URL(ctx.buildWmsFilteredMapRequest(server, params).url).searchParams;
    const original = query(xml);
    const alternative = query(cql);
    assert.ok(original.get('FILTER').includes('Filter'));
    assert.equal(alternative.get('CQL_FILTER'), expected);
    original.delete('FILTER');
    alternative.delete('CQL_FILTER');
    assert.equal(original.toString(), alternative.toString());
    assert.throws(() => query(bad), /WMS_FILTERED_ENCODING/);
  }
}

// 1. Honua + GeoServer WMTS & WCS URL generation
const wmsCtx = evalModule('src/tests/wms-helpers.js', {});
const honuaWmts = wmsCtx.buildWmtsGetTileRequest('honua', {level: 2, tileCol: 0, tileRow: 1});
assert.ok(honuaWmts.url.includes('/ogc/services/default/wmts?'));
assert.ok(honuaWmts.url.includes('TILEMATRIXSET=WebMercatorQuad'));
assert.ok(honuaWmts.url.includes('TILEMATRIX=2'));

const gsWmts = wmsCtx.buildWmtsGetTileRequest('geoserver', {level: 2, tileCol: 0, tileRow: 1});
assert.ok(gsWmts.url.includes('TILEMATRIX=EPSG%3A900913%3A2'));

const honuaWcs = wmsCtx.buildWcsGetCoverageRequest('honua', {coverage: 'bench_raster', bbox: '0,0,1,1', width: 256, height: 256});
assert.ok(honuaWcs.url.includes('/ogc/services/default/wcs?'));
assert.ok(honuaWcs.url.includes('COVERAGE=bench_raster'));
const gc = new URL(wmsCtx.buildWcsGetCoverageRequest('geoserver', {
  coverage: 'gs:test raster', bbox: '-61.1,18.3,-48.3,31.1', width: 128, height: 512,
}).url).searchParams;
assert.equal(gc.get('VERSION'), '2.0.1');
assert.equal(gc.get('COVERAGEID'), 'gs__test raster');
assert.deepEqual(gc.getAll('SUBSET'), ['Long(-61.1,-48.3)', 'Lat(18.3,31.1)']);
assert.equal(gc.get('SCALESIZE'), 'i(128),j(512)');
assert.equal(gc.get('FORMAT'), 'image/tiff');

// 2. wcs.js and wmts.js accept SERVER=honua without throwing
class FakeMetric { add() {} }
const timing = evalModule('src/tests/duration-helpers.js');
const classifier = evalModule("src/tests/explicit-errors.js");
const outcome = evalModule("src/tests/response-outcome.js", {}, {isExplicitError: classifier.isExplicitError, durationToSeconds: timing.durationToSeconds, Counter: FakeMetric, Gauge: FakeMetric, Rate: FakeMetric, Trend: FakeMetric});
const telemetry = evalModule("src/tests/raster-telemetry.js", {}, {outcomeThresholds: outcome.outcomeThresholds, Counter: FakeMetric, Rate: FakeMetric});
const rasterHelpers = evalModule("src/tests/raster-helpers.js");
const schedule = evalModule("src/tests/raster-schedule.js", {}, {durationToSeconds: () => 10});
const stub = {isExplicitError: classifier.isExplicitError, outcomeThresholds: outcome.outcomeThresholds, recordOutcome: outcome.recordOutcome, startRequest: outcome.startRequest, rasterTimeoutSeconds: schedule.rasterTimeoutSeconds, rasterSchedule: schedule.rasterSchedule, NATIVE256_BBOX: rasterHelpers.NATIVE256_BBOX, rasterThresholds: telemetry.rasterThresholds, Rate: FakeMetric, Trend: FakeMetric, durationToSeconds: timing.durationToSeconds, isolatedSchedule: timing.isolatedSchedule, check: () => true, http: {get: () => ({status: 200, headers: {}, timings: {duration: 1}})}};
evalModule('src/tests/wcs.js', {SERVER: 'honua'}, {...stub, buildBbox: () => '0,0,1,1', toBytes: () => new Uint8Array(0), buildWcsGetCoverageRequest: wmsCtx.buildWcsGetCoverageRequest});
const wmts = evalModule('src/tests/wmts.js', {SERVER: 'honua'}, {...stub, validateImageResponse: () => ({ok: true, details: {contentType: 'image/png'}}), buildWmtsGetTileRequest: wmsCtx.buildWmtsGetTileRequest});
assert.deepEqual(Object.values(wmts.options.scenarios).map(s => s.startTime), ['0s', '90s', '240s', '390s']);
assert.ok(Object.values(wmts.options.scenarios).every(s => s.gracefulStop === '30s'));

// 3. MVT tile coordinate math and URLs
const mvtCtx = evalModule('src/tests/mvt-tiles.js', {SERVER: 'honua'}, {...stub, deterministicChoice: arr => arr[0]});
const tile = mvtCtx.lonLatToTile(139.69, 35.69, 12);
assert.equal(tile.z, 12);
assert.ok(tile.x > 0 && tile.y > 0);
assert.ok(mvtCtx.buildMvtRequest('honua', tile).url.includes('/VectorTileServer/tile/12/'));
assert.ok(mvtCtx.buildMvtRequest('geoserver', tile).url.includes('/geoserver/gwc/service/tms/1.0.0/'));
const layer = new Uint8Array([0x1a, 127, 0x78, 2, 0x12, 123, ...Array(123).fill(1)]);
assert.equal(mvtCtx.hasMvtFeature(layer.buffer), true);
assert.equal(mvtCtx.hasMvtFeature(layer.slice(0, -1).buffer), false);
layer[4] = 0x22;
assert.equal(mvtCtx.hasMvtFeature(layer.buffer), false);
layer[4] = 0x12;
const scenario = {name: 'z4_mvt', iterationInTest: 0};
const calls = [];
const scheduleMvt = evalModule('src/tests/mvt-tiles.js', {SERVER: 'geoserver', MVT_SCENARIOS: 'z4'}, {
  ...stub, exec: {scenario}, sampleTile: () => {},
  http: {get(url, options) {
    assert.equal(options.redirects, 0);
    assert.equal(options.headers['Accept-Encoding'], 'gzip, br');
    calls.push(options.tags.tile_case);
    return {status: 200, headers: {'Content-Type': 'application/vnd.mapbox-vector-tile'},
            body: layer.buffer, timings: {duration: 1}};
  }},
});
for (let i = 0; i < 12; i++) {
  scenario.iterationInTest = i;
  scheduleMvt.z4Tile();
}
scenario.name = 'warmup';
scheduleMvt.warmupMvt();
const cycle = ['z4_nyc', 'z4_paris', 'z4_tokyo', 'z4_saopaulo', 'z4_sydney'];
assert.deepEqual(calls, [...cycle, ...cycle, ...cycle.slice(0, 2), undefined]);

// 4. GeoServices PBF URL
const pbfCtx = evalModule('src/tests/geoservices-pbf.js', {SERVER: 'honua'}, {...stub, GEOSERVICES_QUERY_SIZES: {small: 0.25, medium: 0.5, large: 1.0}, randomGeoservicesBbox: () => '0,0,1,1'});
const pbfReq = pbfCtx.buildGeoservicesPbfRequest({bbox: '0,0,1,1', limit: 1000});
assert.ok(pbfReq.url.includes('f=pbf'));
assert.ok(pbfReq.url.includes('resultRecordCount=1000'));

// 5. COG / ImageServer exportImage URL
const cogCtx = evalModule('src/tests/cog-export.js', {SERVER: 'honua'}, {...stub, buildBbox: () => '0,0,1,1', toBytes: () => new Uint8Array(0), validateImageResponse: () => ({ok: true, details: {contentType: 'image/png'}}), buildWcsGetCoverageRequest: wmsCtx.buildWcsGetCoverageRequest});
const cogReq = cogCtx.buildCogExportRequest('honua', {bbox: '0,0,1,1', width: 512, height: 512, format: 'png'});
assert.ok(cogReq.url.includes('/ImageServer/exportImage'));
assert.ok(cogReq.url.includes('size=512,512'));
assert.equal(new URL(cogReq.url).searchParams.get('interpolation'), 'RSP_NearestNeighbor');
assert.match(cogCtx.buildCogExportRequest('geoserver', {bbox: '0,0,1,1', format: 'geotiff'}).url, /FORMAT=image%2Ftiff/);

// 6. RBAC/RLS + field masking validation
const rbacCtx = evalModule('src/tests/rbac-rls.js', {SERVER: 'honua', RBAC_READER_TOKEN: 'tok'}, {...stub, buildItemsUrl: () => ({url: 'http://honua'}), randomBbox: () => '0,0,1,1'});
const rules = {allowedCountry: 'US', allowedCategory: '', maskedFields: ['description', 'population']};
assert.equal(rbacCtx.validateRlsAndMasking({features: [{properties: {country_code: 'US', category: 'park'}}]}, rules), null);
assert.ok(rbacCtx.validateRlsAndMasking({features: [{properties: {country_code: 'JP'}}]}, rules).includes('RLS leak'));
assert.ok(rbacCtx.validateRlsAndMasking({features: [{properties: {country_code: 'US', description: 'secret'}}]}, rules).includes('field masking leak'));

// 7. applyEdits updateResults/deleteResults validation rejects HTTP 200 error payloads
const rwCtx = evalModule('src/tests/mixed-read-write.js', {SERVER: 'honua'}, {...stub, exec: {vu: {idInTest: 1}, scenario: {iterationInTest: 0}}, buildItemsUrl: () => ({url: 'http://honua'}), CATEGORIES: ['park'], ogcChecks: () => ({}), randomBbox: () => '0,0,1,1'});
assert.equal(rwCtx.applyEditsSucceeded({status: 200, json: () => ({updateResults: [{objectId: 1, success: true}]})}, 'updateResults'), true);
assert.equal(rwCtx.applyEditsSucceeded({status: 200, json: () => ({deleteResults: [{objectId: 1, success: true}]})}, 'deleteResults'), true);
assert.equal(rwCtx.applyEditsSucceeded({status: 200, json: () => ({error: {code: 400, message: 'denied'}})}, 'updateResults'), false);
assert.equal(rwCtx.applyEditsSucceeded({status: 200, json: () => ({updateResults: [{objectId: 1, success: false}]})}, 'updateResults'), false);
assert.equal(rwCtx.applyEditsSucceeded({status: 200, json: () => ({deleteResults: []})}, 'deleteResults'), false);
"""], cwd=ROOT, check=True)

    def test_only_complex_ogc_waits_for_post_load_workers_on_both_databases(self):
        runner = load_module("scripts/run-feature-campaign.py", "runner_9795_load")
        tables = ["bench_parcels", "bench_roads"]
        for server in ("honua", "geoserver"):
            db = "postgis-" + server
            with tempfile.TemporaryDirectory() as tmp:
                receipt = Path(tmp) / "post-load.json"
                index = "CREATE INDEX idx_bench_parcels_category_id ON public.bench_parcels USING btree (category, id)"
                replies = ["CREATE INDEX", index, "VACUUM", "0", "0", "1", "0", "0", "0"]
                with patch.object(runner, "command", side_effect=replies) as psql, \
                        patch.object(runner.time, "sleep"):
                    runner.prepare_statistics(db, tables, "v2", "ogc", Path(tmp))
                    self.assertEqual(psql.call_args_list[0].args[-1], index.replace("INDEX ", "INDEX IF NOT EXISTS "))
                    self.assertIn("indisvalid AND indisready AND indislive", psql.call_args_list[1].args[-1])
                    self.assertEqual(psql.call_args_list[2].args[-1], "VACUUM (ANALYZE) public.bench_parcels, public.bench_roads")
                    self.assertTrue(all(db in call.args for call in psql.call_args_list))
                    data = json.loads(receipt.read_text())
                    self.assertIs(data["ready"], True)
                    self.assertEqual(data["index"], index)
                    self.assertEqual(data["workers"], [0, 0, 1, 0, 0, 0])
                with patch.object(runner, "command", side_effect=["CREATE INDEX", ""]), \
                        self.assertRaisesRegex(ValueError, "parcel index"):
                    runner.prepare_statistics(db, tables, "v2", "ogc", Path(tmp))
                self.assertIs(json.loads(receipt.read_text())["ready"], False)
                with patch.object(runner, "command", side_effect=replies[:3]), \
                        patch.object(runner.time, "monotonic", side_effect=[0, 10, 311]), \
                        self.assertRaisesRegex(ValueError, "autovacuum"):
                    runner.prepare_statistics(db, tables, "v2", "ogc", Path(tmp))
                self.assertIs(json.loads(receipt.read_text())["ready"], False)
                for corpus, protocol in (("v1", "ogc"), ("v2", "gsr"), ("raster", "wms")):
                    with patch.object(runner, "command") as psql:
                        runner.prepare_statistics(db, tables, corpus, protocol, Path(tmp))
                        self.assertEqual([call.args[-1] for call in psql.call_args_list],
                                         ["ANALYZE public.bench_parcels", "ANALYZE public.bench_roads"])

    def test_only_complex_ogc_smoke_allows_time_for_the_complete_mix(self):
        runner = load_module("scripts/run-feature-campaign.py", "runner_9795_smoke")
        for corpus, protocol in (("v2", "ogc"), ("v1", "ogc"), ("v2", "gsr"), ("raster", "wms")):
            with self.subTest(corpus=corpus, protocol=protocol):
                warmup, measured = (60, 60) if (corpus, protocol) == ("v2", "ogc") else (2, 3)
                self.assertEqual(runner.smoke_schedule(corpus, protocol),
                                 {"repetitions": 1, "warmup": warmup, "measurement": measured, "smoke": True})
        self.assertEqual(runner.MODES["diagnostic"]["repetitions"], 3)
        self.assertEqual(runner.MODES["comparison"], {"repetitions": 5, "warmup": 180, "measurement": 120})

    def test_complex_ogc_shared_memory_ceiling_matches_without_changing_database_budget(self):
        runner = load_module("scripts/run-feature-campaign.py", "runner_9795_shm")
        for server in ("honua", "geoserver"):
            db = "postgis-" + server
            original = {"services": {server: {"environment": {}}, db: {"healthcheck": {"retries": 30}},
                                     "k6": {"volumes": []}}}
            with patch.object(runner, "command", return_value=json.dumps(original)):
                for corpus, protocol in (("v2", "ogc"), ("v2", "gsr"), ("v1", "ogc")):
                    with self.subTest(server=server, corpus=corpus, protocol=protocol):
                        config = runner.make_compose("owned", server, {}, corpus_key=corpus, protocol=protocol)
                        settings = config["services"][db]
                        expected = 1024 ** 3 if (corpus, protocol) == ("v2", "ogc") else None
                        self.assertEqual(settings.get("shm_size"), expected)
                        self.assertEqual(settings["deploy"]["resources"]["limits"]["memory"], str(4 * 1024 ** 3))

    def test_campaign_runner_v2_corpus_omit_count_and_sql_evidence(self):
        runner = load_module("scripts/run-feature-campaign.py", "runner_9795")
        original = {
            "services": {
                "honua": {"environment": {}},
                "postgis-honua": {
                    "healthcheck": {"retries": 30},
                    "volumes": [{"target": "/docker-entrypoint-initdb.d/01-init.sql", "source": "./data/small/init.sql"}],
                },
                "k6": {"volumes": []},
            }
        }
        with patch.object(runner, "command", return_value=json.dumps(original)):
            composed = runner.make_compose("owned", "honua", {}, number_matched_policy="OmitWhenExpensive", corpus_key="v2")
        self.assertEqual("OmitWhenExpensive", composed["services"]["honua"]["environment"]["OgcFeatures__NumberMatchedPolicy"])
        self.assertEqual("1200", composed["services"]["honua"]["environment"]["LayerPublishing__MaterializationTimeoutSeconds"])
        self.assertEqual(330, composed["services"]["postgis-honua"]["healthcheck"]["retries"])
        mounts = {v["target"]: v["source"] for v in composed["services"]["postgis-honua"]["volumes"]}
        self.assertTrue(mounts["/docker-entrypoint-initdb.d/01-init.sql"].endswith("data/small/init.sql"))
        self.assertTrue(mounts["/docker-entrypoint-initdb.d/02-complex.sql"].endswith("data/complex/init.sql"))

        # GeoServer GSR v2 uses distinct layer IDs per table and fails closed when missing
        corpus = json.loads((ROOT / CORPORA["v2"]).read_text())
        for table, expected_layer in (("bench_parcels", "1"), ("bench_roads", "3"), ("bench_admin_boundaries", "0")):
            url = request_url("geoserver", "gsr", {"table": table}, "http://geoserver:8080", corpus=corpus)
            self.assertIn(f"/FeatureServer/{expected_layer}/query", url)
        with self.assertRaisesRegex(ValueError, "Missing geoserver_gsr_layer"):
            request_url("geoserver", "gsr", {"table": "bench_parcels"}, "http://geoserver:8080", corpus={"tables": {"bench_parcels": {}}})

        # SQL evidence accepts multi-table v2 reads and OmitWhenExpensive (0 counts)
        v2_trace = (
            '2026-12-02 12:00:00.000 UTC [42] LOG:  duration: 1.0 ms  execute S_1: '
            'SELECT id, ST_AsBinary(geom) FROM "public"."bench_parcels" LIMIT 100\n'
            '2026-12-02 12:00:00.001 UTC [42] LOG:  duration: 1.0 ms  execute S_2: '
            'SELECT id, ST_AsBinary(geom) FROM "public"."bench_roads" LIMIT 100\n'
        )
        v2_tables = {("public", "bench_parcels"), ("public", "bench_roads"), ("public", "bench_admin_boundaries")}
        receipt = validate_source_trace(v2_trace, allowed_tables=v2_tables, require_counts=False)
        self.assertEqual(2, receipt["feature_queries"])
        self.assertEqual(0, receipt["source_count_queries"])
        self.assertEqual(["public.bench_parcels", "public.bench_roads"], receipt["feature_relations"])

        # Multi-table DB fingerprint SQL
        fp_sql = db_fingerprint_sql(["bench_parcels", "bench_roads", "bench_admin_boundaries"])
        self.assertIn("bench_parcels", fp_sql)
        self.assertIn("bench_roads", fp_sql)
        self.assertIn("bench_admin_boundaries", fp_sql)

    def test_fairness_audit_and_benchmark_config_recognize_honua_parity_and_env_forwarding(self):
        audit = load_module("scripts/audit-fairness.py", "audit_9795")
        cfg = load_module("scripts/benchmark_config.py", "cfg_9795")
        for test_name in ("wcs", "wmts", "wms-getfeatureinfo", "mvt-tiles", "geoservices-pbf", "cog-export", "mixed-read-write", "rbac-rls"):
            self.assertTrue(audit.supports_test("honua", test_name), f"Expected audit Honua to support {test_name}")
            self.assertTrue(cfg.supports_test("honua", test_name), f"Expected benchmark_config Honua to support {test_name}")
        for test_name in ("wcs", "wmts", "wms-getfeatureinfo", "mvt-tiles", "cog-export"):
            self.assertTrue(audit.supports_test("geoserver", test_name), f"Expected audit GeoServer to support {test_name}")
            self.assertTrue(cfg.supports_test("geoserver", test_name), f"Expected benchmark_config GeoServer to support {test_name}")
        self.assertFalse(cfg.supports_test("geoserver", "geoservices-pbf", geoserver_gsr=False))
        self.assertTrue(cfg.supports_test("geoserver", "geoservices-pbf", geoserver_gsr=True))
        self.assertFalse(cfg.supports_test("geoserver", "mixed-read-write"))
        self.assertFalse(cfg.supports_test("qgis", "wmts"))

        runner_sh = (ROOT / "scripts/run-benchmark.sh").read_text()
        for var in ("MVT_DURATION", "GEOSERVICES_PBF_DURATION", "COG_EXPORT_DURATION",
                    "MIXED_RW_DURATION", "WRITE_PROTOCOL", "RBAC_READER_TOKEN", "HONUA_WCS_COVERAGE", "HONUA_WMTS_PATH"):
            self.assertIn(var, runner_sh)

    def test_report_parser_and_geoserver_adapter_support_all_expanded_tracks(self):
        rep = load_module("scripts/generate-report.py", "report_9795")
        for track in ("mvt-tiles", "geoservices-pbf", "cog-export", "mixed-read-write", "rbac-rls"):
            self.assertEqual(("honua", track, "run1"), rep.parse_result_filename(f"honua-{track}-run1.json"))
            self.assertIn(track, rep.TEST_DEFINITIONS)

        # End-to-end report generation for a standalone expanded track (mvt-tiles)
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            (d / "benchmark-metadata.json").write_text(json.dumps({
                "servers": ["honua"],
                "runs": 1,
                "tests": {"mvt-tiles": {"selected_scenarios": ["z4"]}},
            }))
            (d / "honua-mvt-tiles-run1.json").write_text(json.dumps({
                "metrics": {
                    "http_reqs": {"count": 100, "rate": 10.0},
                    "checks": {"value": 1.0, "passes": 300, "fails": 0},
                    "errors": {"value": 0.0},
                    "http_req_failed": {"value": 0.0},
                    "http_req_duration": {"min": 1.0, "med": 2.0, "p(95)": 4.0, "p(99)": 5.0, "max": 6.0},
                    "http_reqs{tile_level:z4}": {"count": 100, "rate": 10.0},
                    "http_req_duration{tile_level:z4}": {"min": 1.0, "med": 2.0, "p(95)": 4.0, "p(99)": 5.0, "max": 6.0},
                    "errors{tile_level:z4}": {"value": 0.0},
                    "http_req_failed{tile_level:z4}": {"value": 0.0},
                }
            }))
            rep.generate_report(temp, str(d / "report.md"), 1, ["honua"])
            summary = json.loads((d / "report.json").read_text())
            self.assertTrue(summary["valid"], f"Expected valid mvt-tiles report: {summary}")
            self.assertIn("MVT Vector Tiles", (d / "report.md").read_text())

        gs_setup = (ROOT / "adapters/geoserver/setup.sh").read_text()
        self.assertIn('*" mvt-tiles "*)', gs_setup)
        self.assertIn('ENABLE_GWC=1', gs_setup)
        self.assertIn('*" wcs "*|*" cog-export "*)', gs_setup)


if __name__ == "__main__":
    unittest.main()
