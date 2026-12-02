// GeoBench: GeoServices FeatureServer PBF (f=pbf) benchmark.
//
// Exercises binary protobuf feature transfer, larger page sizes (limit=1000),
// and gzip/brotli transport compression.
//
// Usage:
//   k6 run --env SERVER=honua geoservices-pbf.js

import http from "k6/http";
import { check } from "k6";
import { Rate, Trend } from "k6/metrics";
import { durationToSeconds } from "./duration-helpers.js";
import { GEOSERVICES_QUERY_SIZES, randomGeoservicesBbox } from "./geoservices-helpers.js";

var errorRate = new Rate("errors");
var responseTime = new Trend("geoservices_pbf_response_time", true);
var responseBytes = new Trend("geoservices_pbf_response_bytes");
var scenarioDuration = __ENV.GEOSERVICES_PBF_DURATION || "120s";
var warmupDuration = __ENV.GEOSERVICES_PBF_WARMUP || "60s";
var scenarioVus = parseInt(__ENV.GEOSERVICES_PBF_VUS || "10", 10);
var acceptEncoding = __ENV.GEOSERVICES_PBF_ACCEPT_ENCODING || "gzip, br";
var largePageLimit = parseInt(__ENV.GEOSERVICES_PBF_LARGE_LIMIT || "1000", 10);
var selectedScenarios = (__ENV.GEOSERVICES_PBF_SCENARIOS || "small,medium,large,page1000")
  .split(",")
  .map(function (value) { return value.trim(); })
  .filter(function (value) { return value.length > 0; });

export function buildGeoservicesPbfRequest(params) {
  params = params || {};
  var serverName = String(params.server || __ENV.SERVER || "honua").toLowerCase();
  var baseUrl;
  var pathPrefix;
  var serviceId;
  var layerId;
  if (serverName === "honua") {
    baseUrl = __ENV.HONUA_URL || "http://honua:8080";
    pathPrefix = "/rest/services/";
    serviceId = __ENV.HONUA_GSR_SERVICE_ID || __ENV.HONUA_SERVICE_NAME || "default";
    layerId = __ENV.HONUA_GSR_LAYER_ID || __ENV.HONUA_COLLECTION_ID || "1";
  } else if (serverName === "geoserver") {
    baseUrl = __ENV.GEOSERVER_GSR_URL || __ENV.GEOSERVER_URL || "http://geoserver:8080";
    pathPrefix = "/geoserver/gsr/services/";
    serviceId = __ENV.GEOSERVER_GSR_SERVICE || "geobench";
    layerId = __ENV.GEOSERVER_GSR_LAYER_ID || "0";
  } else {
    throw new Error("GeoServices PBF supports honua and geoserver only; got " + serverName);
  }

  var url = baseUrl + pathPrefix + encodeURIComponent(serviceId) +
    "/FeatureServer/" + encodeURIComponent(layerId) + "/query" +
    "?f=pbf" +
    "&where=" + encodeURIComponent(params.where || "1=1") +
    "&outFields=" + encodeURIComponent(params.outFields || "*") +
    "&returnGeometry=true" +
    "&outSR=" + encodeURIComponent(params.outSr || "4326") +
    "&resultRecordCount=" + encodeURIComponent(params.limit || 100);
  if (params.bbox) {
    url += "&geometry=" + encodeURIComponent(params.bbox) +
      "&geometryType=esriGeometryEnvelope&inSR=4326&spatialRel=esriSpatialRelIntersects";
  }
  return {
    url: url,
    name: serverName + ":geoservices-pbf:" + (params.scenarioId || "query"),
  };
}

var VARIANTS = [
  { id: "small", exec: "smallPbf", size: GEOSERVICES_QUERY_SIZES.small, salt: 0xF01, limit: 100 },
  { id: "medium", exec: "mediumPbf", size: GEOSERVICES_QUERY_SIZES.medium, salt: 0xF02, limit: 100 },
  { id: "large", exec: "largePbf", size: GEOSERVICES_QUERY_SIZES.large, salt: 0xF03, limit: 100 },
  { id: "page1000", exec: "page1000Pbf", size: GEOSERVICES_QUERY_SIZES.large, salt: 0xF04, limit: largePageLimit },
].filter(function (variant) {
  return selectedScenarios.indexOf(variant.id) !== -1;
});

if (VARIANTS.length === 0) {
  throw new Error("No GeoServices PBF scenarios selected");
}

var scenarioThresholds = {};
VARIANTS.forEach(function (variant) {
  scenarioThresholds["http_req_duration{bbox_size:" + variant.id + "}"] = ["max>=0"];
  scenarioThresholds["http_reqs{bbox_size:" + variant.id + "}"] = ["count>=0"];
  scenarioThresholds["errors{bbox_size:" + variant.id + "}"] = ["rate<=0"];
  scenarioThresholds["http_req_failed{bbox_size:" + variant.id + "}"] = ["rate<=0"];
});

function buildScenarios() {
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, scenarioVus)),
      duration: warmupDuration,
      exec: "warmupPbf",
      tags: { phase: "warmup" },
      startTime: "0s",
    },
  };
  var offsetSeconds = durationToSeconds(warmupDuration);
  VARIANTS.forEach(function (variant) {
    scenarios[variant.id + "_pbf"] = {
      executor: "constant-vus",
      vus: scenarioVus,
      duration: scenarioDuration,
      exec: variant.exec,
      tags: { bbox_size: variant.id },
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

function runPbf(variant) {
  var req = buildGeoservicesPbfRequest({
    bbox: randomGeoservicesBbox(variant.size, variant.salt),
    limit: variant.limit,
    scenarioId: variant.id,
  });
  var res = http.get(req.url, {
    headers: {
      Accept: "application/x-protobuf, application/octet-stream",
      "Accept-Encoding": acceptEncoding,
    },
    tags: { name: req.name },
    responseType: "binary",
  });
  var contentType = (res.headers["Content-Type"] || res.headers["content-type"] || "").toLowerCase();
  var bodyBytes = res.body && res.body.byteLength !== undefined ? res.body.byteLength : 0;
  var ok = check(res, {
    "status is 200": function () { return res.status === 200; },
    "content-type is protobuf": function () {
      return contentType.indexOf("protobuf") !== -1 || contentType.indexOf("octet-stream") !== -1;
    },
    "non-empty binary pbf": function () { return bodyBytes > 0; },
  });
  errorRate.add(!ok, { bbox_size: variant.id });
  responseTime.add(res.timings.duration, { bbox_size: variant.id });
  responseBytes.add(bodyBytes, { bbox_size: variant.id });
}

function getVariant(id) {
  return VARIANTS.find(function (v) { return v.id === id; });
}

export function smallPbf() { runPbf(getVariant("small")); }
export function mediumPbf() { runPbf(getVariant("medium")); }
export function largePbf() { runPbf(getVariant("large")); }
export function page1000Pbf() { runPbf(getVariant("page1000")); }

export function warmupPbf() {
  VARIANTS.forEach(function (variant) {
    runPbf(variant);
  });
}
