// Per-scenario tags come from the k6 executor. Warmup has no bbox_size tag.
import { sleep } from "k6";
import { Counter, Rate } from "k6/metrics";
import crypto from "k6/crypto";
import execution from "k6/execution";
import { parsePngDimensions, parseTiffDimensions } from "./raster-helpers.js";
import { outcomeThresholds } from "./response-outcome.js";

var responseBytes = new Counter("raster_response_body_bytes");
var outputPixels = new Counter("raster_output_pixels");
var drain = new Rate("raster_drain");
var drainErrors = new Counter("raster_drain_errors");
var drainBytes = new Counter("raster_drain_body_bytes");
var drainPixels = new Counter("raster_drain_pixels");
// k6 gives each VU its own module state.
var reportedFailures = new Set();

// A valid TIFF header does not establish that the pixels or mask were delivered.
var rasterDigests = JSON.parse(__ENV.GEOBENCH_RASTER_BODY_SHA256 || "null");

export function tiffChecks(response, contentType, dimensions, shape) {
  var checks = {
    "status is 200": function () { return response.status === 200; },
    "content-type is tiff": function () { return contentType.indexOf("tiff") !== -1; },
    "TIFF has requested dimensions": function () {
      return dimensions && dimensions.width === shape.width && dimensions.height === shape.height;
    },
  };
  if (rasterDigests) {
    // Identify server replies separately from transport failures. An XML
    // exception still fails the mandatory HTTP 200 and TIFF checks above.
    checks["status 200 or complete HTTP 500 XML"] = function () {
      return response.status === 200 || (response.status === 500 && response.error_code === 1500
        && contentType.split(";", 1)[0].trim() === "application/xml"
        && response.body !== null && response.body.byteLength > 0);
    };
    checks["TIFF matches preflight SHA-256"] = function () {
      return response.body !== null && crypto.sha256(response.body, "hex") === rasterDigests[shape.id];
    };
  }
  return checks;
}

export function logFirstRasterFailure(suite, server, shape, format, response, contentType, dimensions) {
  var scenario = execution.scenario.name;
  if (reportedFailures.has(scenario)) return;
  reportedFailures.add(scenario);

  var mediaType = contentType.split(";", 1)[0].trim();
  var validType = mediaType.length <= 96 && /^[a-z0-9][a-z0-9!#$&^_.+-]*\/[a-z0-9][a-z0-9!#$&^_.+-]*$/.test(mediaType);
  var alternate = format === "tiff" ? parsePngDimensions : parseTiffDimensions;
  var record = {
    event: "raster_first_failure",
    suite: suite,
    server: server,
    vu: execution.vu.idInTest,
    scenario: scenario,
    phase: scenario.startsWith("warmup_") ? "warmup" : scenario === "route_probe" ? scenario : "measured",
    bbox_size: shape.id,
    expected: { format: format, width: shape.width, height: shape.height },
    status: response.status,
    content_type: validType ? mediaType : null,
    body_bytes: response.body ? response.body.byteLength : 0,
    observed_dimensions: dimensions || alternate(response.body),
  };
  if (rasterDigests && format === "tiff") {
    record.expected.sha256 = rasterDigests[shape.id];
    record.observed_sha256 = response.body ? crypto.sha256(response.body, "hex") : null;
  }
  if (Number.isInteger(response.error_code) && response.error_code > 0) {
    record.k6_error_code = response.error_code;
  }
  console.warn(JSON.stringify(record));
}

// Sample the constant-VU executor's monotonic progress immediately after http.get.
// Parsing and checksum work must not move a completed request into gracefulStop.
export function rasterInDrain() {
  var scenario = execution.scenario;
  if (scenario.name.startsWith("warmup_") || scenario.name === "route_probe") return null;
  var progress = scenario.progress;
  if (!Number.isFinite(progress) || progress < 0) {
    throw new Error("Invalid raster measurement progress");
  }
  return progress >= 1;
}

export function recordRasterDelivery(ok, bytes, dimensions, drained) {
  responseBytes.add(ok ? bytes : 0);
  outputPixels.add(ok ? dimensions.width * dimensions.height : 0);
  if (drained === null) return;
  drain.add(drained);
  drainErrors.add(drained && !ok ? 1 : 0);
  drainBytes.add(drained && ok ? bytes : 0);
  drainPixels.add(drained && ok ? dimensions.width * dimensions.height : 0);
  // At the cutoff, k6 can expose progress=1 just before it cancels the
  // constant-VU scheduling loop. Yield only after a late HTTP completion
  // so the same VU does not immediately issue a second, post-window GET.
  // The independent audit still rejects drain counts above the VU limit.
  if (drained) sleep(0.1);
}

export function rasterThresholds(scenarios) {
  if (__ENV.GEOBENCH_RASTER_ROUTE_PROBE === "1") {
    return {
      http_reqs: ["count==1"], iterations: ["count==1"], errors: ["rate==0"],
      http_req_failed: ["rate==0"], raster_output_pixels: ["count>0"],
    };
  }
  var thresholds = outcomeThresholds(scenarios.map(function (scenario) {
    return "bbox_size:" + scenario.id;
  }));
  scenarios.forEach(function (scenario) {
    var warmup = "{warmup_product:" + scenario.id + "}";
    thresholds["http_reqs" + warmup] = ["count>0"];
    thresholds["errors" + warmup] = ["rate>=0"];
    thresholds["http_req_failed" + warmup] = ["rate>=0"];
    thresholds["wrong_answers" + warmup] = ["rate<=0"];
    var tag = "{bbox_size:" + scenario.id + "}";
    ["http_req_waiting", "http_req_receiving"].forEach(function (metric) {
      thresholds[metric + tag] = ["max>=0"];
    });
    ["raster_response_body_bytes", "raster_output_pixels",
      "raster_drain_errors", "raster_drain_body_bytes", "raster_drain_pixels"].forEach(function (metric) {
      thresholds[metric + tag] = ["count>=0"];
    });
    thresholds["raster_drain" + tag] = ["rate>=0"];
  });
  return thresholds;
}
