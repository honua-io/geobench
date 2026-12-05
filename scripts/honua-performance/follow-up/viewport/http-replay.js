// Drive a fixed set of mixed OGC first-page requests and check every ordered ID.
import exec from "k6/execution";
import http from "k6/http";
import { SharedArray } from "k6/data";
import { Rate } from "k6/metrics";
import { buildItemsUrl } from "../../../../src/tests/helpers.js";
import { arrival } from "../../admission/arrivals.js";

const exporting = __ENV.EXPORT_QUERIES === "true";
const valid = new Rate("valid_page");
const workloadNames = ["bbox", "equality", "range", "prefix"];
const cases = new SharedArray("cases", () => exporting ? [] : JSON.parse(open("/out/oracle-" + __ENV.LAYOUT + ".json")));
export const options = exporting ? { vus: 1, iterations: 1 } : {
  scenarios: { replay: {
    executor: "shared-iterations", vus: Number(__ENV.CLIENTS), iterations: Number(__ENV.REQUESTS),
    maxDuration: "5m", gracefulStop: "30s",
  } },
  thresholds: Object.assign(
    { valid_page: ["rate==1"], http_req_failed: ["rate==0"] },
    Object.fromEntries(workloadNames.map((name) => ["http_req_duration{workload:" + name + "}", ["max>=0"]])),
    Object.fromEntries(workloadNames.map((name) => ["http_reqs{workload:" + name + "}", ["count>0"]])),
  ),
  summaryTrendStats: ["med", "p(95)", "p(99)", "max"],
};

export default function () {
  if (exporting) return;
  const expected = cases[exec.scenario.iterationInTest % cases.length];
  const response = http.get(expected.url, { tags: { name: "items", workload: expected.workload } });
  let ok = false;
  if (response.status === 200) {
    try {
      const data = response.json();
      ok = data.type === "FeatureCollection" && data.numberReturned === expected.ids.length &&
        Array.isArray(data.features) && data.features.length === expected.ids.length &&
        data.features.every((feature, i) => feature.type === "Feature" && Number(feature.id) === expected.ids[i] &&
          feature.geometry.type === "Point" && Array.isArray(feature.geometry.coordinates) &&
          feature.geometry.coordinates.length === 2 && typeof feature.properties.feature_name === "string") &&
        Array.isArray(data.links) && data.links.filter(link => link.rel === "next").length === Number(expected.more);
    } catch (_) {
      ok = false;
    }
  }
  if (!ok) console.error("Unexpected page for " + expected.url + " (HTTP " + response.status + ")");
  valid.add(ok);
}

export function handleSummary(data) {
  if (!exporting) return { stdout: JSON.stringify(data.metrics.valid_page.values) + "\n" };
  const queries = [];
  for (let i = 0; i < 600; i++) {
    const { workload, query } = arrival(i);
    queries.push({ workload, url: buildItemsUrl(query).url });
  }
  return { stdout: JSON.stringify(queries) + "\n" };
}
