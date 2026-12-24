// GeoBench: Authenticated RBAC / Row-Level Security (RLS) + Field Masking benchmark.
//
// Measures authenticated feature reads with role-scoped RLS predicates and
// server-side field masking, while verifying in setup() that anonymous access
// is rejected and restricted rows/fields never leak.
//
// Usage:
//   k6 run --env SERVER=honua --env RBAC_READER_TOKEN=... --env RLS_ALLOWED_COUNTRY=US \
//     --env MASKED_FIELDS=description,population rbac-rls.js

import http from "k6/http";
import { check } from "k6";
import { Rate, Trend } from "k6/metrics";
import { buildItemsUrl, randomBbox } from "./helpers.js";
import { durationToSeconds } from "./duration-helpers.js";
import { isExplicitError } from "./explicit-errors.js";
import { outcomeThresholds, recordOutcome, startRequest } from "./response-outcome.js";

var securityLeakRate = new Rate("security_leaks");
var responseTime = new Trend("rbac_rls_response_time", true);

var scenarioDuration = __ENV.RBAC_RLS_DURATION || "120s";
var warmupDuration = __ENV.RBAC_RLS_WARMUP || "30s";
var scenarioVus = parseInt(__ENV.RBAC_RLS_VUS || "10", 10);
var authHeaderName = __ENV.RBAC_AUTH_HEADER || "Authorization";
var authToken = __ENV.RBAC_READER_TOKEN || __ENV.HONUA_API_KEY || "";
var authPrefix = __ENV.RBAC_AUTH_PREFIX !== undefined
  ? __ENV.RBAC_AUTH_PREFIX
  : (authHeaderName.toLowerCase() === "authorization" ? "Bearer " : "");
var allowedCountry = __ENV.RLS_ALLOWED_COUNTRY || "";
var allowedCategory = __ENV.RLS_ALLOWED_CATEGORY || "";
var maskedFields = (__ENV.MASKED_FIELDS || "description")
  .split(",")
  .map(function (f) { return f.trim(); })
  .filter(function (f) { return f.length > 0; });
var requireUnauthorizedRejection = (__ENV.RBAC_REQUIRE_UNAUTH_REJECT || "1") === "1";

export function validateRlsAndMasking(payload, rules) {
  if (!payload || !Array.isArray(payload.features)) {
    return "missing features array";
  }
  for (var i = 0; i < payload.features.length; i++) {
    var props = (payload.features[i] && payload.features[i].properties) || {};
    if (rules.allowedCountry && props.country_code !== rules.allowedCountry) {
      return "RLS leak: unexpected country_code=" + props.country_code;
    }
    if (rules.allowedCategory && props.category !== rules.allowedCategory) {
      return "RLS leak: unexpected category=" + props.category;
    }
    for (var j = 0; j < rules.maskedFields.length; j++) {
      var field = rules.maskedFields[j];
      if (Object.prototype.hasOwnProperty.call(props, field) && props[field] !== null && props[field] !== "***") {
        return "field masking leak: exposed " + field;
      }
    }
  }
  return null;
}

function buildAuthHeaders() {
  var headers = { Accept: "application/geo+json, application/json" };
  if (authToken) {
    headers[authHeaderName] = authPrefix + authToken;
  }
  return headers;
}

var warmupSeconds = durationToSeconds(warmupDuration);

export var options = {
  scenarios: {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(4, scenarioVus)),
      duration: warmupDuration,
      exec: "runAuthenticatedQuery",
      tags: { phase: "warmup" },
      startTime: "0s",
    },
    rbac_rls_bbox: {
      executor: "constant-vus",
      vus: scenarioVus,
      duration: scenarioDuration,
      exec: "runAuthenticatedQuery",
      tags: { workload: "rbac_rls", query_type: "rbac_rls" },
      startTime: String(warmupSeconds) + "s",
    },
  },
  thresholds: Object.assign({
    security_leaks: ["rate<=0"],
  }, outcomeThresholds(["query_type:rbac_rls"])),
};

export function setup() {
  if (!authToken) {
    throw new Error("RBAC/RLS benchmark requires RBAC_READER_TOKEN (or HONUA_API_KEY)");
  }
  if (requireUnauthorizedRejection) {
    var req = buildItemsUrl({ bbox: randomBbox(5.0, 0xB01), limit: 10 });
    var unauth = http.get(req.url, {
      headers: { Accept: "application/geo+json" },
      responseCallback: http.expectedStatuses(401, 403),
    });
    if (unauth.status !== 401 && unauth.status !== 403) {
      throw new Error("Expected unauthenticated RBAC request to return 401/403, got HTTP " + unauth.status);
    }
  }
}

export function runAuthenticatedQuery() {
  var req = buildItemsUrl({ bbox: randomBbox(5.0, 0xB02), limit: 100 });
  var res = http.get(req.url, startRequest({
    headers: buildAuthHeaders(),
    tags: { name: "rbac-rls:bbox", workload: "rbac_rls" },
    responseType: "text",
  }));
  var leak = null;
  var parsed = null;
  if (res.status === 200) {
    try {
      parsed = res.json();
      leak = validateRlsAndMasking(parsed, {
        allowedCountry: allowedCountry,
        allowedCategory: allowedCategory,
        maskedFields: maskedFields,
      });
    } catch (_) {
      leak = "malformed JSON";
    }
  }
  var ok = check(res, {
    "status is 200": function () { return res.status === 200; },
    "no RLS or field masking leak": function () { return leak === null; },
  });
  securityLeakRate.add(leak !== null && !isExplicitError(res));
  recordOutcome(res, ok);
  responseTime.add(res.timings.duration);
}
