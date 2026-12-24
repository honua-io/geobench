// GeoBench: Spatial bounding box benchmarks (small, medium, large).
//
// Usage: k6 run --env SERVER=honua spatial-bbox.js

import http from "k6/http";
import { check } from "k6";
import { Trend } from "k6/metrics";
import { isolatedSchedule } from "./duration-helpers.js";
import { buildItemsUrl, ogcChecks, randomPointBbox } from "./helpers.js";
import { outcomeThresholds, recordOutcome, startRequest } from "./response-outcome.js";

var responseTime = new Trend("ogc_response_time", true);
var scenarioDuration = __ENV.SPATIAL_BBOX_DURATION || "120s";
var warmupDuration = __ENV.SPATIAL_BBOX_WARMUP || "60s";
var scenarioVus = parseInt(__ENV.SPATIAL_BBOX_VUS || "10", 10);
var selectedBboxSizes = (__ENV.SPATIAL_BBOX_SCENARIOS || "small,medium,large")
  .split(",")
  .map(function (value) {
    return value.trim();
  })
  .filter(function (value) {
    return value.length > 0;
  });

var BBOX_VARIANTS = [
  { id: "small", exec: "smallBbox" },
  { id: "medium", exec: "mediumBbox" },
  { id: "large", exec: "largeBbox" },
].filter(function (variant) {
  return selectedBboxSizes.indexOf(variant.id) !== -1;
});

if (BBOX_VARIANTS.length === 0) {
  throw new Error("No spatial-bbox scenarios selected");
}

var scenarioThresholds = outcomeThresholds(BBOX_VARIANTS.map(function (variant) {
  return "bbox_size:" + variant.id;
}));

function buildScenarios() {
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, scenarioVus)),
      duration: warmupDuration,
      exec: "warmupSpatialBbox",
      tags: { phase: "warmup" },
    },
  };

  BBOX_VARIANTS.forEach(function (variant) {
    scenarios[variant.id + "_bbox"] = {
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
  discardResponseBodies: true,
  scenarios: buildScenarios(),
  thresholds: scenarioThresholds,
};

// Small: ~0.1 degree (city-scale)
export function smallBbox() {
  var req = buildItemsUrl({ bbox: randomPointBbox(0.1, 0x401) });
  var res = http.get(req.url, startRequest({ tags: { name: req.name }, headers: { "Accept-Encoding": "identity" }, responseType: "text" }));
  var ok = check(res, ogcChecks(req));
  recordOutcome(res, ok);
  responseTime.add(res.timings.duration);
}

// Medium: ~5 degrees (country-scale)
export function mediumBbox() {
  var req = buildItemsUrl({ bbox: randomPointBbox(5.0, 0x402) });
  var res = http.get(req.url, startRequest({ tags: { name: req.name }, headers: { "Accept-Encoding": "identity" }, responseType: "text" }));
  var ok = check(res, ogcChecks(req));
  recordOutcome(res, ok);
  responseTime.add(res.timings.duration);
}

// Large: ~30 degrees (continental-scale)
export function largeBbox() {
  var req = buildItemsUrl({ bbox: randomPointBbox(30.0, 0x403) });
  var res = http.get(req.url, startRequest({ tags: { name: req.name }, headers: { "Accept-Encoding": "identity" }, responseType: "text" }));
  var ok = check(res, ogcChecks(req));
  recordOutcome(res, ok);
  responseTime.add(res.timings.duration);
}

export function warmupSpatialBbox() {
  BBOX_VARIANTS.forEach(function (variant) {
    if (variant.id === "small") {
      smallBbox();
    } else if (variant.id === "medium") {
      mediumBbox();
    } else if (variant.id === "large") {
      largeBbox();
    }
  });
}
