// GeoBench: Native COG / ImageServer exportImage raster benchmark.
//
// Exercises Cloud-Optimized GeoTIFF window reads and dynamic raster export via
// Honua ImageServer (/rest/services/{id}/ImageServer/exportImage) and optional
// GeoServer WCS/GeoTIFF comparison.
//
// Usage:
//   k6 run --env SERVER=honua cog-export.js
//   k6 run --env SERVER=geoserver cog-export.js

import http from "k6/http";
import { check } from "k6";
import { Rate, Trend } from "k6/metrics";
import { durationToSeconds } from "./duration-helpers.js";
import { buildBbox, toBytes, validateImageResponse } from "./raster-helpers.js";
import { buildWcsGetCoverageRequest } from "./wms-helpers.js";

var errorRate = new Rate("errors");
var responseTime = new Trend("cog_export_response_time", true);
var scenarioDuration = __ENV.COG_EXPORT_DURATION || "120s";
var warmupDuration = __ENV.COG_EXPORT_WARMUP || "60s";
var scenarioVus = parseInt(__ENV.COG_EXPORT_VUS || "10", 10);
var exportFormat = (__ENV.COG_EXPORT_FORMAT || "png").toLowerCase();
var selectedScenarios = (__ENV.COG_EXPORT_SCENARIOS || "small,medium,large,hd512")
  .split(",")
  .map(function (value) { return value.trim(); })
  .filter(function (value) { return value.length > 0; });

var SERVER_NAME = (function () {
  var name = (__ENV.SERVER || "honua").toLowerCase();
  if (name !== "honua" && name !== "geoserver") {
    throw new Error("COG export suite supports honua and geoserver only; got " + name);
  }
  return name;
}());

function hasTiffSignature(body) {
  var bytes = toBytes(body);
  if (bytes.length < 4) return false;
  var le = bytes[0] === 0x49 && bytes[1] === 0x49 && (bytes[2] === 0x2a || bytes[2] === 0x2b) && bytes[3] === 0x00;
  var be = bytes[0] === 0x4d && bytes[1] === 0x4d && bytes[2] === 0x00 && (bytes[3] === 0x2a || bytes[3] === 0x2b);
  return le || be;
}

export function buildCogExportRequest(serverName, params) {
  params = params || {};
  var name = String(serverName || SERVER_NAME).toLowerCase();
  var width = params.width || 256;
  var height = params.height || 256;
  var format = (params.format || exportFormat || "png").toLowerCase();
  if (name === "honua") {
    var baseUrl = __ENV.HONUA_URL || "http://honua:8080";
    var serviceId = __ENV.HONUA_IMAGESERVER_ID || __ENV.HONUA_COG_SERVICE_ID || __ENV.HONUA_SERVICE_NAME || "default";
    var url = baseUrl + "/rest/services/" + encodeURIComponent(serviceId) + "/ImageServer/exportImage" +
      "?bbox=" + encodeURIComponent(params.bbox) +
      "&bboxSR=4326&imageSR=4326" +
      "&size=" + width + "," + height +
      "&format=" + encodeURIComponent(format) +
      "&f=image";
    return {
      url: url,
      name: "honua:cog-export:" + (params.scenarioId || "export"),
      format: format,
      expectedSize: { width: width, height: height },
    };
  }

  if (name === "geoserver") {
    var gsReq = buildWcsGetCoverageRequest("geoserver", {
      coverage: __ENV.GEOSERVER_WCS_COVERAGE || "geobench:bench_raster",
      bbox: params.bbox,
      width: width,
      height: height,
      format: format === "tiff" ? "GeoTIFF" : "image/png",
    });
    return {
      url: gsReq.url,
      name: "geoserver:cog-export:" + (params.scenarioId || "export"),
      format: format,
      expectedSize: { width: width, height: height },
    };
  }

  throw new Error("COG export suite supports honua and geoserver only; got " + name);
}

var SCENARIOS = [
  { id: "small", size: 0.1, width: 256, height: 256, salt: 0xD01, exec: "smallCog" },
  { id: "medium", size: 5.0, width: 256, height: 256, salt: 0xD02, exec: "mediumCog" },
  { id: "large", size: 30.0, width: 256, height: 256, salt: 0xD03, exec: "largeCog" },
  { id: "hd512", size: 5.0, width: 512, height: 512, salt: 0xD04, exec: "hd512Cog" },
].filter(function (scenario) {
  return selectedScenarios.indexOf(scenario.id) !== -1;
});

if (SCENARIOS.length === 0) {
  throw new Error("No COG export scenarios selected");
}

var scenarioThresholds = {};
SCENARIOS.forEach(function (scenario) {
  scenarioThresholds["http_req_duration{bbox_size:" + scenario.id + "}"] = ["max>=0"];
  scenarioThresholds["http_reqs{bbox_size:" + scenario.id + "}"] = ["count>=0"];
  scenarioThresholds["errors{bbox_size:" + scenario.id + "}"] = ["rate<=0"];
  scenarioThresholds["http_req_failed{bbox_size:" + scenario.id + "}"] = ["rate<=0"];
});

function buildScenarios() {
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, scenarioVus)),
      duration: warmupDuration,
      exec: "warmupCog",
      tags: { phase: "warmup" },
      startTime: "0s",
    },
  };
  var offsetSeconds = durationToSeconds(warmupDuration);
  SCENARIOS.forEach(function (scenario) {
    scenarios[scenario.id + "_cog"] = {
      executor: "constant-vus",
      vus: scenarioVus,
      duration: scenarioDuration,
      exec: scenario.exec,
      tags: { bbox_size: scenario.id },
      startTime: String(offsetSeconds) + "s",
    };
    offsetSeconds += durationToSeconds(scenarioDuration);
  });
  return scenarios;
}

export var options = {
  scenarios: buildScenarios(),
  thresholds: Object.assign({ errors: ["rate<=0"] }, scenarioThresholds),
};

function runCog(scenario) {
  var req = buildCogExportRequest(SERVER_NAME, {
    bbox: buildBbox(scenario.size, scenario.salt),
    width: scenario.width,
    height: scenario.height,
    format: exportFormat,
    scenarioId: scenario.id,
  });
  var res = http.get(req.url, { tags: { name: req.name }, responseType: "binary" });
  var isTiff = req.format === "tiff" || req.format === "geotiff";
  var contentType = (res.headers["Content-Type"] || res.headers["content-type"] || "").toLowerCase();
  var ok;
  if (isTiff) {
    ok = check(res, {
      "status is 200": function () { return res.status === 200; },
      "content-type is tiff": function () { return contentType.indexOf("tiff") !== -1; },
      "body has tiff signature": function () { return hasTiffSignature(res.body); },
    });
  } else {
    var validation = validateImageResponse(res, req.expectedSize);
    ok = check(res, {
      "status is 200": function () { return res.status === 200; },
      "content-type is png": function () { return validation.details.contentType.indexOf("image/png") !== -1; },
      "body is valid png with expected dimensions": function () { return validation.ok; },
    });
  }
  errorRate.add(!ok, { bbox_size: scenario.id });
  responseTime.add(res.timings.duration, { bbox_size: scenario.id });
}

function getScenario(id) {
  return SCENARIOS.find(function (s) { return s.id === id; });
}

export function smallCog() { runCog(getScenario("small")); }
export function mediumCog() { runCog(getScenario("medium")); }
export function largeCog() { runCog(getScenario("large")); }
export function hd512Cog() { runCog(getScenario("hd512")); }

export function warmupCog() {
  SCENARIOS.forEach(function (scenario) {
    runCog(scenario);
  });
}
