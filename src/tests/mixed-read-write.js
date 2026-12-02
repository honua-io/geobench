// GeoBench: Mixed concurrent read + write benchmark.
//
// Runs concurrent spatial/attribute readers alongside transactional writers
// (GeoServices applyEdits OR OGC API Features Part 4 Transactions: POST/PUT/DELETE)
// so read tail latency and write throughput are measured under realistic contention.
// Each write cycle cleans up the synthetic feature it inserts.
//
// Usage:
//   k6 run --env SERVER=honua --env WRITE_PROTOCOL=applyedits mixed-read-write.js
//   k6 run --env SERVER=honua --env WRITE_PROTOCOL=ogc-part4 mixed-read-write.js

import http from "k6/http";
import exec from "k6/execution";
import { check } from "k6";
import { Rate, Trend } from "k6/metrics";
import { buildItemsUrl, CATEGORIES, ogcChecks, randomBbox } from "./helpers.js";
import { durationToSeconds } from "./duration-helpers.js";

var readErrorRate = new Rate("read_errors");
var writeErrorRate = new Rate("write_errors");
var overallErrorRate = new Rate("errors");
var readLatency = new Trend("mixed_read_latency", true);
var writeLatency = new Trend("mixed_write_latency", true);

var scenarioDuration = __ENV.MIXED_RW_DURATION || "120s";
var warmupDuration = __ENV.MIXED_RW_WARMUP || "30s";
var readerVus = parseInt(__ENV.MIXED_RW_READER_VUS || "16", 10);
var writerVus = parseInt(__ENV.MIXED_RW_WRITER_VUS || "4", 10);
var writeProtocol = (__ENV.WRITE_PROTOCOL || "ogc-part4").toLowerCase();
var baseUrl = __ENV.HONUA_URL || "http://honua:8080";
var serviceId = __ENV.HONUA_SERVICE_NAME || "default";
var collectionId = __ENV.HONUA_WRITE_COLLECTION_ID || __ENV.HONUA_COLLECTION_ID || "1";
var apiKey = __ENV.HONUA_API_KEY || "";

export function authHeaders(contentType) {
  var headers = { Accept: "application/json" };
  if (contentType) headers["Content-Type"] = contentType;
  if (apiKey) headers["X-API-Key"] = apiKey;
  if (__ENV.AUTH_BEARER_TOKEN) headers["Authorization"] = "Bearer " + __ENV.AUTH_BEARER_TOKEN;
  return headers;
}

export function buildOgcTransactionFeature(seq) {
  var lon = 139.6 + ((seq % 100) * 0.001);
  var lat = 35.6 + ((Math.floor(seq / 100) % 100) * 0.001);
  return {
    type: "Feature",
    geometry: { type: "Point", coordinates: [lon, lat] },
    properties: {
      feature_name: "geobench_rw_" + seq,
      category: CATEGORIES[seq % CATEGORIES.length],
      status: "active",
      priority: (seq % 5) + 1,
      temperature: 20.5,
      population: 1000,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      country_code: "JP",
      description: "geobench mixed read/write synthetic feature",
    },
  };
}

export function buildApplyEditsPayload(seq, objectId) {
  var lon = 139.6 + ((seq % 100) * 0.001);
  var lat = 35.6 + ((Math.floor(seq / 100) % 100) * 0.001);
  var attrs = {
    feature_name: "geobench_rw_" + seq,
    category: CATEGORIES[seq % CATEGORIES.length],
    status: "active",
    priority: (seq % 5) + 1,
    temperature: 21.0,
    population: 1000,
    country_code: "JP",
    description: "geobench mixed read/write synthetic feature",
  };
  if (objectId !== undefined && objectId !== null) {
    attrs.id = objectId;
    return {
      f: "json",
      updates: JSON.stringify([{ geometry: { x: lon, y: lat, spatialReference: { wkid: 4326 } }, attributes: attrs }]),
    };
  }
  return {
    f: "json",
    adds: JSON.stringify([{ geometry: { x: lon, y: lat, spatialReference: { wkid: 4326 } }, attributes: attrs }]),
  };
}

var warmupSeconds = durationToSeconds(warmupDuration);

export var options = {
  scenarios: {
    warmup_reads: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(4, readerVus)),
      duration: warmupDuration,
      exec: "runReader",
      tags: { phase: "warmup", workload: "read" },
      startTime: "0s",
    },
    concurrent_readers: {
      executor: "constant-vus",
      vus: readerVus,
      duration: scenarioDuration,
      exec: "runReader",
      tags: { workload: "read", query_type: "read" },
      startTime: String(warmupSeconds) + "s",
    },
    concurrent_writers: {
      executor: "constant-vus",
      vus: writerVus,
      duration: scenarioDuration,
      exec: "runWriter",
      tags: { workload: "write", query_type: "write", write_protocol: writeProtocol },
      startTime: String(warmupSeconds) + "s",
    },
  },
  thresholds: {
    errors: ["rate<=0"],
    read_errors: ["rate<=0"],
    write_errors: ["rate<=0"],
    "http_req_duration{query_type:read}": ["max>=0"],
    "http_reqs{query_type:read}": ["count>=0"],
    "errors{query_type:read}": ["rate<=0"],
    "http_req_failed{query_type:read}": ["rate<=0"],
    "http_req_duration{query_type:write}": ["max>=0"],
    "http_reqs{query_type:write}": ["count>=0"],
    "errors{query_type:write}": ["rate<=0"],
    "http_req_failed{query_type:write}": ["rate<=0"],
  },
};

export function runReader() {
  var iter = exec.scenario.iterationInTest;
  var req = (iter % 2 === 0)
    ? buildItemsUrl({ bbox: randomBbox(5.0, 0xA10 + (iter % 17)), limit: 100 })
    : buildItemsUrl({ filterSpec: { type: "eq", field: "category", value: CATEGORIES[iter % CATEGORIES.length] }, limit: 100 });
  var res = http.get(req.url, { headers: authHeaders(), tags: { name: req.name, workload: "read" }, responseType: "text" });
  var ok = check(res, ogcChecks(req));
  readErrorRate.add(!ok);
  overallErrorRate.add(!ok);
  readLatency.add(res.timings.duration);
}

function runOgcPart4Cycle(seq) {
  var itemsUrl = baseUrl + "/ogc/features/collections/" + encodeURIComponent(collectionId) + "/items";
  var feature = buildOgcTransactionFeature(seq);
  var createRes = http.post(itemsUrl, JSON.stringify(feature), {
    headers: authHeaders("application/geo+json"),
    tags: { name: "ogc-part4:create", workload: "write" },
  });
  var createdId = null;
  if (createRes.status === 201 || createRes.status === 200) {
    var location = createRes.headers["Location"] || createRes.headers["location"] || "";
    var match = location.match(/\/items\/([^/?#]+)/);
    if (match) createdId = match[1];
    else {
      try {
        var parsed = createRes.json();
        if (parsed && parsed.id !== undefined) createdId = String(parsed.id);
      } catch (_) {}
    }
  }
  var ok = check(createRes, {
    "ogc create succeeded": function () { return (createRes.status === 201 || createRes.status === 200) && createdId !== null; },
  });
  var totalMs = createRes.timings.duration;
  if (createdId !== null) {
    feature.properties.priority = ((seq + 1) % 5) + 1;
    var itemUrl = itemsUrl + "/" + encodeURIComponent(createdId);
    var updateRes = http.put(itemUrl, JSON.stringify(feature), {
      headers: authHeaders("application/geo+json"),
      tags: { name: "ogc-part4:update", workload: "write" },
    });
    totalMs += updateRes.timings.duration;
    var delRes = http.del(itemUrl, null, {
      headers: authHeaders(),
      tags: { name: "ogc-part4:delete", workload: "write" },
    });
    totalMs += delRes.timings.duration;
    ok = ok && check(updateRes, {
      "ogc update succeeded": function () { return updateRes.status === 200 || updateRes.status === 204; },
    }) && check(delRes, {
      "ogc delete succeeded": function () { return delRes.status === 200 || delRes.status === 204; },
    });
  }
  writeErrorRate.add(!ok);
  overallErrorRate.add(!ok);
  writeLatency.add(totalMs);
}

export function applyEditsSucceeded(response, resultKey) {
  if (!response || response.status !== 200) {
    return false;
  }
  var body;
  try {
    body = response.json();
  } catch (_) {
    return false;
  }
  if (!body || typeof body !== "object" || body.error) {
    return false;
  }
  var results = body[resultKey];
  if (!Array.isArray(results) || results.length === 0) {
    return false;
  }
  return results.every(function (item) {
    return item && item.success === true;
  });
}

function runApplyEditsCycle(seq) {
  var editsUrl = baseUrl + "/rest/services/" + encodeURIComponent(serviceId) +
    "/FeatureServer/" + encodeURIComponent(collectionId) + "/applyEdits";
  var addRes = http.post(editsUrl, buildApplyEditsPayload(seq, null), {
    headers: authHeaders("application/x-www-form-urlencoded"),
    tags: { name: "applyEdits:add", workload: "write" },
  });
  var addOk = applyEditsSucceeded(addRes, "addResults");
  var oid = null;
  if (addOk) {
    try {
      var addBody = addRes.json();
      oid = addBody.addResults[0].objectId;
    } catch (_) {}
  }
  var ok = check(addRes, {
    "applyEdits add succeeded": function () { return addOk && oid !== null && oid !== undefined; },
  });
  var totalMs = addRes.timings.duration;
  if (oid !== null && oid !== undefined) {
    var updRes = http.post(editsUrl, buildApplyEditsPayload(seq + 1, oid), {
      headers: authHeaders("application/x-www-form-urlencoded"),
      tags: { name: "applyEdits:update", workload: "write" },
    });
    totalMs += updRes.timings.duration;
    var delRes = http.post(editsUrl, { f: "json", deletes: String(oid) }, {
      headers: authHeaders("application/x-www-form-urlencoded"),
      tags: { name: "applyEdits:delete", workload: "write" },
    });
    totalMs += delRes.timings.duration;
    ok = ok && check(updRes, {
      "applyEdits update succeeded": function () { return applyEditsSucceeded(updRes, "updateResults"); },
    }) && check(delRes, {
      "applyEdits delete succeeded": function () { return applyEditsSucceeded(delRes, "deleteResults"); },
    });
  }
  writeErrorRate.add(!ok);
  overallErrorRate.add(!ok);
  writeLatency.add(totalMs);
}

export function runWriter() {
  var seq = (exec.vu.idInTest * 100000) + exec.scenario.iterationInTest;
  if (writeProtocol === "applyedits") {
    runApplyEditsCycle(seq);
  } else {
    runOgcPart4Cycle(seq);
  }
}
