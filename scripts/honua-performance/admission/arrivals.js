// Run this single-generator probe with the GeoBench checkout mounted at /benchmark.
import exec from "k6/execution";
import http from "k6/http";
import { Counter } from "k6/metrics";
import { CATEGORIES, HOTSPOTS, buildItemsUrl } from "../../../src/tests/helpers.js";

const order = ["bbox", "equality", "range", "bbox", "equality", "prefix", "bbox", "range", "equality", "bbox"];
const valid = new Counter("valid_responses");
const busy = new Counter("responses_503");
const failed = new Counter("other_failures");

export const options = {
  scenarios: {
    load: {
      executor: "constant-arrival-rate",
      rate: Number(__ENV.RATE),
      timeUnit: "1s",
      duration: __ENV.DURATION,
      preAllocatedVUs: 80,
      maxVUs: 80,
      gracefulStop: "10s",
    },
  },
  thresholds: Object.fromEntries(
    ["bbox", "equality", "range", "prefix"].map((name) => [
      "http_req_duration{workload:" + name + "}", ["max>=0"],
    ])
  ),
  summaryTrendStats: ["med", "p(95)", "p(99)", "max"],
};

// A counter-based hash keeps the input sequence independent of k6's VU assignment.
function unit(index, salt) {
  let value = Math.imul(index ^ salt, 0x21f0aaad);
  value = Math.imul(value ^ (value >>> 15), 0x735a2d97);
  return ((value ^ (value >>> 15)) >>> 0) / 4294967296;
}

function params(workload, index) {
  if (workload === "bbox") {
    const size = 0.5 + 10 * unit(index, 5002);
    const center = HOTSPOTS[Math.floor(HOTSPOTS.length * unit(index, 5003))];
    const shift = size * (unit(index, 5004) - 0.5);
    const x = center.lon - size / 2 + shift;
    const y = center.lat - size / 2 + shift;
    return { bbox: [x, y, x + size, y + size].map((v) => v.toFixed(4)).join(",") };
  }
  if (workload === "equality") {
    const value = CATEGORIES[Math.floor(CATEGORIES.length * unit(index, 5005))];
    return { filterSpec: { type: "eq", field: "category", value } };
  }
  if (workload === "range") {
    const low = -20 + 60 * unit(index, 5006);
    return { filterSpec: { type: "between", field: "temperature", low, high: low + 10 } };
  }
  const prefix = "feature_" + Math.floor(1000 * unit(index, 5007));
  return { filterSpec: { type: "prefix", field: "feature_name", prefix } };
}

export function arrival(index) {
  const workload = order[index % order.length];
  return { workload, query: params(workload, index) };
}

export default function () {
  const { workload, query } = arrival(exec.scenario.iterationInTest);
  const request = buildItemsUrl(query);
  const result = http.get(request.url, { tags: { name: request.name, workload }, responseType: "text" });
  let collection;
  if (result.status === 200) {
    try {
      collection = result.json();
    } catch (_) {
      collection = null;
    }
  }
  const ok = collection && collection.type === "FeatureCollection" &&
    Array.isArray(collection.features) && collection.features.length <= 100 && request.validate(result);
  valid.add(ok ? 1 : 0);
  busy.add(result.status === 503 ? 1 : 0);
  failed.add(!ok && result.status !== 503 ? 1 : 0);
}
