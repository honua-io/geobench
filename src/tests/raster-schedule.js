import { durationToSeconds } from "./duration-helpers.js";

// Each iteration issues one HTTP request. k6's default HTTP timeout is 60 s.
// Reserve that interval for in-flight requests before starting another load.
export function rasterSchedule(selected, settings) {
  if (__ENV.GEOBENCH_RASTER_ROUTE_PROBE === "1") {
    return { route_probe: {
      executor: "shared-iterations", vus: 1, iterations: 1, maxDuration: "30s", gracefulStop: "0s",
      exec: settings.exec(selected[0]), tags: { bbox_size: selected[0].id },
    } };
  }
  var drainSeconds = 60;
  var scenarios = {
    warmup: {
      executor: "constant-vus",
      vus: Math.max(1, Math.min(5, settings.vus)),
      duration: settings.warmup,
      gracefulStop: drainSeconds + "s",
      exec: settings.warmupExec,
      tags: { phase: "warmup" },
      startTime: "0s",
    },
  };
  var offset = durationToSeconds(settings.warmup) + drainSeconds;
  selected.forEach(function (scenario) {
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
