// GeoBench: WMS GetFeatureInfo benchmarks.
//
// Secondary raster-equivalent track:
// - compares WMS GetFeatureInfo around deterministic hotspots
// - small / medium / large hot regions
//
// Usage: k6 run --env SERVER=geoserver wms-getfeatureinfo.js

import http from "k6/http";
import { check } from "k6";
import { Trend } from "k6/metrics";
import { isolatedSchedule } from "./duration-helpers.js";
import { lookupFailure, returnedIds } from "./feature-lookup.js";
import { fixtureOracle, hasLookupOracle, lookupBbox } from "./fixture-lookup.js";
import { lookupThresholds, recordFoundFeatures } from "./lookup-outcome.js";
import { buildGetFeatureInfoRequest, RASTER_SIZES } from "./raster-helpers.js";
import { recordOutcome, startRequest } from "./response-outcome.js";

var responseTime = new Trend("wms_getfeatureinfo_response_time", true);
var scenarioDuration = __ENV.WMS_GETFEATUREINFO_DURATION || "120s";
var warmupDuration = __ENV.WMS_GETFEATUREINFO_WARMUP || "60s";
var scenarioVus = parseInt(__ENV.WMS_GETFEATUREINFO_VUS || "10", 10);
var selectedBboxSizes = (__ENV.WMS_GETFEATUREINFO_SCENARIOS || "small,medium,large")
  .split(",")
  .map(function (value) {
    return value.trim();
  })
  .filter(function (value) {
    return value.length > 0;
  });

function supportedServerName() {
  var name = (__ENV.SERVER || "geoserver").toLowerCase();
  if (name !== "geoserver" && name !== "qgis" && name !== "honua") {
    throw new Error(
      "WMS GetFeatureInfo suite currently supports honua, geoserver, and qgis only; got " + name
    );
  }
  return name === "honua" ? "honua_wms" : name;
}

var SERVER_NAME = supportedServerName();
var BBOX_VARIANTS = [
  { id: "small", exec: "smallGetFeatureInfo", size: RASTER_SIZES.small, salt: 0x901 },
  { id: "medium", exec: "mediumGetFeatureInfo", size: RASTER_SIZES.medium, salt: 0x902 },
  { id: "large", exec: "largeGetFeatureInfo", size: RASTER_SIZES.large, salt: 0x903 },
].filter(function (variant) {
  return selectedBboxSizes.indexOf(variant.id) !== -1;
});

if (BBOX_VARIANTS.length === 0) {
  throw new Error("No WMS GetFeatureInfo scenarios selected");
}

var scenarioThresholds = lookupThresholds(BBOX_VARIANTS.map(function (variant) {
  return "bbox_size:" + variant.id;
}));

function buildScenarios() {
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, scenarioVus)),
      duration: warmupDuration,
      exec: "warmupWmsGetFeatureInfo",
      tags: { phase: "warmup" },
    },
  };

  BBOX_VARIANTS.forEach(function (variant) {
    scenarios[variant.id + "_info"] = {
      executor: "constant-vus",
      vus: scenarioVus,
      duration: scenarioDuration,
      exec: variant.exec,
      tags: { bbox_size: variant.id },
    };
  });

  return isolatedSchedule(scenarios);
}

export var options = {
  scenarios: buildScenarios(),
  thresholds: scenarioThresholds,
};

// Both servers search three pixels around the centre of pixel (128, 128).
var LOOKUP = { imageSize: 256, column: 128.5, row: 128.5, tolerance: 3, limit: 10 };

function selectsExpectedFeatures(features, bbox) {
  var ids = returnedIds(features.map(function (feature) { return feature.properties; }));
  return lookupFailure(ids, fixtureOracle(Object.assign({ bbox: bbox }, LOOKUP))) === null;
}

function returnedFeatures(response) {
  try {
    var parsed = response.json();
    return parsed !== null && typeof parsed === "object" && Array.isArray(parsed.features) ? parsed.features : null;
  } catch (_) {
    return null;
  }
}

function runGetFeatureInfo(sizeDeg, salt, bboxSize) {
  var bbox = lookupBbox(Object.assign({ sizeDeg: sizeDeg, salt: salt }, LOOKUP));
  var req = buildGetFeatureInfoRequest(SERVER_NAME, {
    bbox: bbox,
    width: 256,
    height: 256,
    crs: "CRS:84",
    infoFormat: "application/json",
    i: 128,
    j: 128,
    featureCount: 10,
  });

  var res = http.get(req.url, startRequest({ tags: { name: req.name }, responseType: "text" }));
  var contentType = (res.headers["Content-Type"] || res.headers["content-type"] || "").toLowerCase();
  var features = returnedFeatures(res);
  var ok = check(res, {
    "status is 200": function () {
      return res.status === 200;
    },
    "content-type is json": function () {
      return contentType.indexOf("json") !== -1;
    },
    "body holds the expected features": function () {
      return features !== null && (!hasLookupOracle() || selectsExpectedFeatures(features, bbox));
    },
  });

  recordOutcome(res, ok);
  if (ok) recordFoundFeatures(features.length);
  responseTime.add(res.timings.duration, { bbox_size: bboxSize });
}

export function smallGetFeatureInfo() {
  runGetFeatureInfo(RASTER_SIZES.small, 0x901, "small");
}

export function mediumGetFeatureInfo() {
  runGetFeatureInfo(RASTER_SIZES.medium, 0x902, "medium");
}

export function largeGetFeatureInfo() {
  runGetFeatureInfo(RASTER_SIZES.large, 0x903, "large");
}

export function warmupWmsGetFeatureInfo() {
  smallGetFeatureInfo();
  mediumGetFeatureInfo();
  largeGetFeatureInfo();
}
