import { durationToSeconds } from "./duration-helpers.js";

export function rasterTimeoutSeconds() {
  var timeout = Number(__ENV.RASTER_TIMEOUT_SECONDS || "60");
  if (!Number.isInteger(timeout) || timeout < 1 || timeout > 60) {
    throw new Error("RASTER_TIMEOUT_SECONDS must be an integer between 1 and 60");
  }
  return timeout;
}

// Each iteration issues one HTTP request with a bounded timeout.
// Reserve that interval for in-flight requests before starting another load.
export function rasterSchedule(selected, settings) {
  if (__ENV.GEOBENCH_RASTER_ROUTE_PROBE === "1") {
    return { route_probe: {
      executor: "shared-iterations", vus: 1, iterations: 1, maxDuration: "30s", gracefulStop: "0s",
      exec: settings.exec(selected[0]), tags: { bbox_size: selected[0].id },
    } };
  }
  var drainSeconds = rasterTimeoutSeconds();
  var scenarios = {};
  var offset = 0;
  selected.forEach(function (scenario) {
    scenarios["warmup_" + scenario.id] = {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, settings.vus)),
      duration: settings.warmup,
      gracefulStop: drainSeconds + "s",
      exec: settings.exec(scenario),
      tags: { phase: "warmup", warmup_product: scenario.id },
      startTime: offset + "s",
    };
    offset += durationToSeconds(settings.warmup) + drainSeconds;
    scenarios[scenario.id + "_" + settings.suffix] = {
      executor: "constant-vus",
      vus: settings.vus,
      duration: settings.duration,
      gracefulStop: drainSeconds + "s",
      exec: settings.exec(scenario),
      tags: { bbox_size: scenario.id },
      startTime: offset + "s",
    };
    offset += durationToSeconds(settings.duration) + drainSeconds;
  });
  return scenarios;
}
