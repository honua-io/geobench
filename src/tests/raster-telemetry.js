// Per-scenario tags come from the k6 executor. Warmup has no bbox_size tag.
import { Counter } from "k6/metrics";
import execution from "k6/execution";
import { parsePngDimensions, parseTiffDimensions } from "./raster-helpers.js";

var responseBytes = new Counter("raster_response_body_bytes");
var outputPixels = new Counter("raster_output_pixels");
// k6 gives each VU its own module state. Warmup can exercise several shapes.
var reportedFailures = new Set();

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
    phase: scenario === "warmup" || scenario === "route_probe" ? scenario : "measured",
    bbox_size: shape.id,
    expected: { format: format, width: shape.width, height: shape.height },
    status: response.status,
    content_type: validType ? mediaType : null,
    body_bytes: response.body ? response.body.byteLength : 0,
    observed_dimensions: dimensions || alternate(response.body),
  };
  if (Number.isInteger(response.error_code) && response.error_code > 0) {
    record.k6_error_code = response.error_code;
  }
  console.warn(JSON.stringify(record));
}

export function recordRasterDelivery(ok, bytes, dimensions) {
  responseBytes.add(ok ? bytes : 0);
  outputPixels.add(ok ? dimensions.width * dimensions.height : 0);
}

export function rasterThresholds(scenarios) {
  if (__ENV.GEOBENCH_RASTER_ROUTE_PROBE === "1") {
    return {
      http_reqs: ["count==1"], iterations: ["count==1"], errors: ["rate==0"],
      http_req_failed: ["rate==0"], raster_output_pixels: ["count>0"],
    };
  }
  var thresholds = { errors: ["rate<=0"] };
  scenarios.forEach(function (scenario) {
    var tag = "{bbox_size:" + scenario.id + "}";
    ["http_req_duration", "http_req_waiting", "http_req_receiving"].forEach(function (metric) {
      thresholds[metric + tag] = ["max>=0"];
    });
    ["http_reqs", "raster_response_body_bytes", "raster_output_pixels"].forEach(function (metric) {
      thresholds[metric + tag] = ["count>=0"];
    });
    thresholds["errors" + tag] = ["rate<=0"];
    thresholds["http_req_failed" + tag] = ["rate<=0"];
  });
  return thresholds;
}
