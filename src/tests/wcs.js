// GeoBench: WCS GetCoverage benchmark.
//
// Usage:
//   k6 run --env SERVER=honua wcs.js
//   k6 run --env SERVER=geoserver wcs.js

import http from "k6/http";
import { check } from "k6";
import { Rate, Trend } from "k6/metrics";
import { rasterSchedule, rasterTimeoutSeconds } from "./raster-schedule.js";
import { NATIVE256_BBOX, coverageBbox, parseTiffDimensions } from "./raster-helpers.js";
import { logFirstRasterFailure, rasterThresholds, recordRasterDelivery } from "./raster-telemetry.js";
import { buildWcsGetCoverageRequest } from "./wms-helpers.js";

var errorRate = new Rate("errors");
var responseTime = new Trend("wcs_response_time", true);
var scenarioDuration = __ENV.WCS_DURATION || "120s";
var warmupDuration = __ENV.WCS_WARMUP || "60s";
var scenarioVus = parseInt(__ENV.WCS_VUS || "10", 10);
var selectedScenarios = (__ENV.WCS_SCENARIOS || "small,medium,large")
  .split(",")
  .map(function (value) {
    return value.trim();
  })
  .filter(function (value) {
    return value.length > 0;
  });

var SERVER_NAME = (function () {
  var name = (__ENV.SERVER || "geoserver").toLowerCase();
  if (name !== "geoserver" && name !== "honua") {
    throw new Error("WCS suite supports honua and geoserver only in this harness; got " + name);
  }
  return name;
}());

var coverageId = SERVER_NAME === "honua"
  ? (__ENV.HONUA_WCS_COVERAGE || __ENV.WCS_COVERAGE || "coverage_0")
  : (__ENV.GEOSERVER_WCS_COVERAGE || __ENV.WCS_COVERAGE || "geobench:bench_raster");

var defaultFormat = SERVER_NAME === "honua"
  ? (__ENV.HONUA_WCS_FORMAT || __ENV.WCS_FORMAT || "image/tiff")
  : (__ENV.WCS_FORMAT || "GeoTIFF");

var COVERAGE_SIZES = {
  small: 0.1,
  medium: 5.0,
  large: 30.0,
  source16: 0.8,
  source384: 19.2,
};

var COVERAGE_SALTS = {
  small: 0xC11,
  medium: 0xC12,
  large: 0xC13,
  source16: 0xC14,
  source384: 0xC15,
};

var SCENARIOS = [
  { id: "small", width: 256, height: 256, salt: COVERAGE_SALTS.small },
  { id: "medium", width: 256, height: 256, salt: COVERAGE_SALTS.medium },
  { id: "large", width: 256, height: 256, salt: COVERAGE_SALTS.large },
  { id: "native256", width: 256, height: 256, bbox: NATIVE256_BBOX },
  { id: "source16", width: 256, height: 256, salt: COVERAGE_SALTS.source16 },
  { id: "source384", width: 256, height: 256, salt: COVERAGE_SALTS.source384 },
].filter(function (scenario) {
  return selectedScenarios.indexOf(scenario.id) !== -1;
});

if (SCENARIOS.length === 0) {
  throw new Error("No WCS scenarios selected");
}

export var options = {
  discardResponseBodies: true,
  scenarios: rasterSchedule(SCENARIOS, {
    vus: scenarioVus, duration: scenarioDuration, warmup: warmupDuration,
    warmupExec: "warmupWcs", suffix: "coverage",
    exec: function (scenario) { return scenario.id + "Coverage"; },
  }),
  thresholds: rasterThresholds(SCENARIOS),
};

function findScenario(id) {
  return SCENARIOS.find(function (scenario) {
    return scenario.id === id;
  });
}

function runCoverage(scenario) {
  var req = buildWcsGetCoverageRequest(SERVER_NAME, {
    coverage: coverageId,
    scenarioId: scenario.id,
    bbox: coverageBbox(COVERAGE_SIZES[scenario.id], scenario.salt, scenario.bbox),
    width: scenario.width,
    height: scenario.height,
    format: defaultFormat,
  });

  var res = http.get(req.url, {
    tags: { name: req.name },
    responseType: "binary",
    timeout: rasterTimeoutSeconds() + "s",
    redirects: 0,
  });

  var contentType = (res.headers["Content-Type"] || res.headers["content-type"] || "").toLowerCase();
  var dimensions = parseTiffDimensions(res.body);
  var ok = check(res, {
    "status is 200": function () {
      return res.status === 200;
    },
    "content-type is tiff": function () {
      return contentType.indexOf("tiff") !== -1;
    },
    "TIFF has requested dimensions": function () {
      return dimensions && dimensions.width === scenario.width && dimensions.height === scenario.height;
    },
  });

  if (!ok) {
    logFirstRasterFailure("wcs", SERVER_NAME, scenario, "tiff", res, contentType, dimensions);
  }
  recordRasterDelivery(ok, res.body ? res.body.byteLength : 0, dimensions);
  errorRate.add(!ok);
  responseTime.add(res.timings.duration);
}

export function smallCoverage() {
  runCoverage(findScenario("small"));
}

export function mediumCoverage() {
  runCoverage(findScenario("medium"));
}

export function largeCoverage() {
  runCoverage(findScenario("large"));
}

export function native256Coverage() {
  runCoverage(findScenario("native256"));
}

export function source16Coverage() {
  runCoverage(findScenario("source16"));
}

export function source384Coverage() {
  runCoverage(findScenario("source384"));
}

export function warmupWcs() {
  runCoverage(SCENARIOS[(__VU - 1 + __ITER) % SCENARIOS.length]);
}
