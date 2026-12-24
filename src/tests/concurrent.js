// GeoBench: Concurrency ramp benchmarks (1, 10, 50, 100 VUs).
//
// Mixed workload: 40% spatial bbox, 30% equality filter, 20% range filter, 10% prefix filter.
// Usage: k6 run --env SERVER=honua concurrent.js

import http from "k6/http";
import { check } from "k6";
import { Trend } from "k6/metrics";
import { isolatedSchedule } from "./duration-helpers.js";
import {
  deterministicChoice,
  deterministicInt,
  deterministicRange,
  deterministicUnit,
} from "./deterministic.js";
import {
  buildItemsUrl,
  ogcChecks,
  randomPointBbox,
  CATEGORIES,
} from "./helpers.js";
import { outcomeThresholds, recordOutcome, startRequest } from "./response-outcome.js";

var responseTime = new Trend("ogc_response_time", true);
var workloadNames = ["bbox", "equality", "range", "like"];
var scenarioDuration = __ENV.CONCURRENT_DURATION || "120s";
var warmupDuration = __ENV.CONCURRENT_WARMUP || "60s";
var concurrencyLevels = (__ENV.CONCURRENT_LEVELS || "1,10,50,100")
  .split(",")
  .map(function (value) {
    return value.trim();
  })
  .filter(function (value) {
    return value.length > 0;
  });
var selectedWorkloadNames = (__ENV.CONCURRENT_WORKLOADS || "bbox,equality,range,like")
  .split(",")
  .map(function (value) {
    return value.trim();
  })
  .filter(function (value) {
    return workloadNames.indexOf(value) !== -1;
  });

if (concurrencyLevels.length === 0) {
  throw new Error("No concurrent levels selected");
}

if (selectedWorkloadNames.length === 0) {
  throw new Error("No concurrent workloads selected");
}

function measuredSelectors() {
  var selectors = [];
  concurrencyLevels.forEach(function (level) {
    selectors.push("concurrency:" + level);
    selectedWorkloadNames.forEach(function (workload) {
      selectors.push("concurrency:" + level + ",workload:" + workload);
    });
  });
  return selectors;
}
var scenarioThresholds = outcomeThresholds(measuredSelectors());

export var options = {
  discardResponseBodies: true,
  scenarios: buildScenarios(),
  thresholds: scenarioThresholds,
};

function buildScenarios() {
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: 5,
      duration: warmupDuration,
      exec: "warmupConcurrent",
      tags: { phase: "warmup" },
    },
  };

  concurrencyLevels.forEach(function (level) {
    var vus = parseInt(level, 10);
    scenarios["vus_" + level] = {
      executor: "constant-vus",
      vus: vus,
      duration: scenarioDuration,
      exec: "mixedWorkload",
      tags: { concurrency: level },
    };
  });

  return isolatedSchedule(scenarios);
}

function chooseWorkload() {
  if (selectedWorkloadNames.length !== workloadNames.length) {
    return selectedWorkloadNames[deterministicInt(selectedWorkloadNames.length, 0x501)];
  }

  var roll = deterministicUnit(0x501);
  if (roll < 0.4) {
    return "bbox";
  }
  if (roll < 0.7) {
    return "equality";
  }
  if (roll < 0.9) {
    return "range";
  }
  return "like";
}

export function mixedWorkload() {
  var selectedWorkload = chooseWorkload();
  var req;
  var workload;

  if (selectedWorkload === "bbox") {
    // Spatial bbox query (varying sizes)
    var size = deterministicRange(0.5, 10.5, 0x502);
    req = buildItemsUrl({ bbox: randomPointBbox(size, 0x503) });
    workload = "bbox";
  } else if (selectedWorkload === "equality") {
    // Equality filter query
    var cat = deterministicChoice(CATEGORIES, 0x504);
    req = buildItemsUrl({
      filterSpec: { type: "eq", field: "category", value: cat },
    });
    workload = "equality";
  } else if (selectedWorkload === "range") {
    // Range filter query
    var low = deterministicRange(-20, 40, 0x505);
    req = buildItemsUrl({
      filterSpec: { type: "between", field: "temperature", low: low, high: low + 10 },
    });
    workload = "range";
  } else {
    // Prefix filter query
    var prefix = "feature_" + deterministicInt(1000, 0x506);
    req = buildItemsUrl({
      filterSpec: { type: "prefix", field: "feature_name", prefix: prefix },
    });
    workload = "like";
  }

  var metricTags = { workload: workload };
  var res = http.get(req.url, startRequest({ tags: { name: req.name, workload: workload }, headers: { "Accept-Encoding": "identity" }, responseType: "text" }, metricTags));
  var ok = check(res, ogcChecks(req));
  recordOutcome(res, ok, metricTags);
  responseTime.add(res.timings.duration, metricTags);
}

export function warmupConcurrent() {
  mixedWorkload();
}
