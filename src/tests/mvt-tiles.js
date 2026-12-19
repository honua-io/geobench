// GeoBench: Mapbox Vector Tiles (MVT / .pbf / .mvt) benchmark.
//
// Compares vector tile serving across zoom levels (z4, z8, z12, z14) over
// deterministic hotspot regions with configurable gzip/brotli compression.
//
// Usage:
//   k6 run --env SERVER=honua mvt-tiles.js
//   k6 run --env SERVER=geoserver mvt-tiles.js

import http from "k6/http";
import { check } from "k6";
import { Rate, Trend } from "k6/metrics";
import { isolatedSchedule } from "./duration-helpers.js";
import exec from "k6/execution";
import { sampleTile } from "./tile-samples.js";

var errorRate = new Rate("errors");
var responseTime = new Trend("mvt_response_time", true);
var responseBytes = new Trend("mvt_response_bytes");
var scenarioDuration = __ENV.MVT_DURATION || "120s";
var warmupDuration = __ENV.MVT_WARMUP || "60s";
var scenarioVus = parseInt(__ENV.MVT_VUS || "10", 10);
var acceptEncoding = __ENV.MVT_ACCEPT_ENCODING || "gzip, br";
var selectedScenarios = (__ENV.MVT_SCENARIOS || "z4,z8,z12,z14")
  .split(",")
  .map(function (value) { return value.trim(); })
  .filter(function (value) { return value.length > 0; });

var HOTSPOTS = [
  { name: "nyc", lon: -73.98, lat: 40.75 },
  { name: "paris", lon: 2.35, lat: 48.86 },
  { name: "tokyo", lon: 139.69, lat: 35.69 },
  { name: "saopaulo", lon: -46.63, lat: -23.55 },
  { name: "sydney", lon: 151.21, lat: -33.87 },
];

// The city-center tiles for Paris, Tokyo and Sydney at z14 are empty
// in the seed-42 small fixture. Use the nearest fixture point to each
// city for this level so both endpoints must serve non-empty tiles.
var Z14_HOTSPOTS = [
  { name: "nyc", lon: -73.963441, lat: 40.752956 }, // feature_76827
  { name: "paris", lon: 2.330699, lat: 48.82681 }, // feature_27306
  { name: "tokyo", lon: 139.684563, lat: 35.705878 }, // feature_63777
  { name: "saopaulo", lon: -46.637044, lat: -23.551846 }, // feature_3985
  { name: "sydney", lon: 151.220142, lat: -33.881505 }, // feature_58049
];

export function lonLatToTile(lon, lat, z) {
  var n = Math.pow(2, z);
  var latRad = (lat * Math.PI) / 180.0;
  var x = Math.floor(((lon + 180.0) / 360.0) * n);
  var y = Math.floor(
    ((1.0 - Math.log(Math.tan(latRad) + 1.0 / Math.cos(latRad)) / Math.PI) / 2.0) * n
  );
  return {
    z: z,
    x: Math.max(0, Math.min(n - 1, x)),
    y: Math.max(0, Math.min(n - 1, y)),
  };
}

export function buildMvtRequest(serverName, tile) {
  var name = String(serverName || __ENV.SERVER || "honua").toLowerCase();
  if (name === "honua") {
    var baseUrl = __ENV.HONUA_URL || "http://honua:8080";
    var mode = (__ENV.HONUA_MVT_MODE || "vectortileserver").toLowerCase();
    var serviceId = __ENV.HONUA_SERVICE_NAME || "default";
    var layerId = __ENV.HONUA_MVT_LAYER_ID || __ENV.HONUA_COLLECTION_ID || "1";
    var url;
    if (mode === "tiles") {
      url = baseUrl + "/tiles/" + encodeURIComponent(layerId) + "/" + tile.z + "/" + tile.x + "/" + tile.y + ".mvt";
    } else if (mode === "ogc-tiles") {
      url = baseUrl + "/ogc/tiles/collections/" + encodeURIComponent(layerId) +
        "/tiles/WebMercatorQuad/" + tile.z + "/" + tile.y + "/" + tile.x + "?f=mvt";
    } else {
      url = baseUrl + "/rest/services/" + encodeURIComponent(serviceId) +
        "/VectorTileServer/tile/" + tile.z + "/" + tile.y + "/" + tile.x + ".pbf";
    }
    return { url: url, name: "honua:mvt:z" + tile.z };
  }

  if (name === "geoserver") {
    var gsBase = __ENV.GEOSERVER_URL || "http://geoserver:8080";
    var gsLayer = __ENV.GEOSERVER_MVT_LAYER || "geobench:bench_points";
    var gsMode = (__ENV.GEOSERVER_MVT_MODE || "tms").toLowerCase();
    var gsUrl;
    if (gsMode === "wmts") {
      gsUrl = gsBase + "/geoserver/gwc/service/wmts?SERVICE=WMTS&VERSION=1.0.0&REQUEST=GetTile" +
        "&LAYER=" + encodeURIComponent(gsLayer) +
        "&STYLE=&TILEMATRIXSET=EPSG:900913" +
        "&TILEMATRIX=EPSG:900913:" + tile.z +
        "&TILECOL=" + tile.x + "&TILEROW=" + tile.y +
        "&FORMAT=" + encodeURIComponent("application/vnd.mapbox-vector-tile");
    } else {
      // TMS uses inverted Y compared to Slippy/XYZ tiles.
      var tmsY = Math.pow(2, tile.z) - 1 - tile.y;
      gsUrl = gsBase + "/geoserver/gwc/service/tms/1.0.0/" +
        encodeURIComponent(gsLayer) + "@EPSG%3A900913@pbf/" +
        tile.z + "/" + tile.x + "/" + tmsY + ".pbf";
    }
    return { url: gsUrl, name: "geoserver:mvt:z" + tile.z };
  }

  throw new Error("MVT suite supports honua and geoserver only; got " + name);
}

var SERVER_NAME = (function () {
  var name = (__ENV.SERVER || "honua").toLowerCase();
  if (name !== "honua" && name !== "geoserver") {
    throw new Error("MVT suite supports honua and geoserver only; got " + name);
  }
  return name;
}());

var SCENARIOS = [
  { id: "z4", zoom: 4, exec: "z4Tile" },
  { id: "z8", zoom: 8, exec: "z8Tile" },
  { id: "z12", zoom: 12, exec: "z12Tile" },
  { id: "z14", zoom: 14, exec: "z14Tile" },
].filter(function (scenario) {
  return selectedScenarios.indexOf(scenario.id) !== -1;
});

if (SCENARIOS.length === 0) {
  throw new Error("No MVT scenarios selected");
}

var scenarioThresholds = {};
SCENARIOS.forEach(function (scenario) {
  scenarioThresholds["http_req_duration{tile_level:" + scenario.id + "}"] = ["max>=0"];
  scenarioThresholds["http_reqs{tile_level:" + scenario.id + "}"] = ["count>=0"];
  scenarioThresholds["errors{tile_level:" + scenario.id + "}"] = ["rate<=0"];
  scenarioThresholds["http_req_failed{tile_level:" + scenario.id + "}"] = ["rate<=0"];
  HOTSPOTS.forEach(function (spot) {
    scenarioThresholds["http_reqs{tile_case:" + scenario.id + "_" + spot.name + "}"] = ["count>0"];
  });
});

function buildScenarios() {
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, scenarioVus)),
      duration: warmupDuration,
      exec: "warmupMvt",
      tags: { phase: "warmup" },
    },
  };
  SCENARIOS.forEach(function (scenario) {
    scenarios[scenario.id + "_mvt"] = {
      executor: "constant-vus",
      vus: scenarioVus,
      duration: scenarioDuration,
      exec: scenario.exec,
      tags: { tile_level: scenario.id },
    };
  });
  return isolatedSchedule(scenarios);
}

export var options = {
  scenarios: buildScenarios(),
  thresholds: Object.assign({
    errors: ["rate<=0"],
    "http_reqs{phase:warmup}": ["count>0"],
  }, scenarioThresholds),
};

// A complete single layer with a point feature is required on every request.
// Stop at the first feature. The offline replay inspects all features in each
// retained tile against the source, outside the timed workload.
export function hasMvtFeature(body) {
  if (!body || body.byteLength < 128 || body.byteLength > 8388608) return false;
  var bytes = new Uint8Array(body);
  var pos = 0;
  function length() {
    var n = 0;
    for (var shift = 0; shift <= 21 && pos < bytes.length; shift += 7) {
      var b = bytes[pos++];
      n += (b & 127) << shift;
      if (b < 128) return n;
    }
    return -1;
  }
  if (bytes[pos++] !== 0x1a || length() !== bytes.length - pos) return false;
  while (pos < bytes.length) {
    var field = bytes[pos++];
    var n = length();
    if (n < 0) return false;
    if (field === 0x78 || field === 0x28) continue; // layer version or extent
    if (n > bytes.length - pos) return false;
    if (field === 0x12) return n > 0;
    if (field !== 0x0a && field !== 0x1a && field !== 0x22) return false;
    pos += n;
  }
  return false;
}

function runMvt(scenario) {
  // Ordinals are shared across VUs and restart at each scenario. A slower
  // endpoint therefore sees a prefix of exactly the same five-city cycle.
  var spots = scenario.zoom === 14 ? Z14_HOTSPOTS : HOTSPOTS;
  var spot = spots[exec.scenario.iterationInTest % spots.length];
  var tile = lonLatToTile(spot.lon, spot.lat, scenario.zoom);
  var req = buildMvtRequest(SERVER_NAME, tile);
  var product = scenario.id + "_" + spot.name;
  var tags = { name: req.name };
  if (exec.scenario.name !== "warmup") tags.tile_case = product;
  req.headers = {
    Accept: "application/vnd.mapbox-vector-tile, application/x-protobuf",
    "Accept-Encoding": acceptEncoding,
  };
  var res = http.get(req.url, {
    headers: req.headers,
    redirects: 0,
    tags: tags,
    responseType: "binary",
  });

  var contentType = (res.headers["Content-Type"] || res.headers["content-type"] || "").toLowerCase();
  var bodyBytes = res.body && res.body.byteLength !== undefined ? res.body.byteLength : 0;
  var ok = check(res, {
    "status is 200": function () {
      return res.status === 200;
    },
    "content-type is mvt/pbf": function () {
      return /^(application\/(vnd\.mapbox-vector-tile|x-protobuf|protobuf|octet-stream))(;|$)/.test(contentType);
    },
    "non-empty MVT layer": function () {
      return hasMvtFeature(res.body);
    },
  });

  errorRate.add(!ok);
  responseTime.add(res.timings.duration);
  responseBytes.add(bodyBytes);
  if (ok) sampleTile(SERVER_NAME, "mvt-tiles", product, req, res, spots.length);
}

function getScenario(id) {
  return SCENARIOS.find(function (s) { return s.id === id; });
}

export function z4Tile() { runMvt(getScenario("z4")); }
export function z8Tile() { runMvt(getScenario("z8")); }
export function z12Tile() { runMvt(getScenario("z12")); }
export function z14Tile() { runMvt(getScenario("z14")); }

export function warmupMvt() {
  SCENARIOS.forEach(function (scenario) {
    runMvt(scenario);
  });
}
