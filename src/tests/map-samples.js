// Only the public synthetic request parameters are recorded. Never write a
// deployment URL, credentials, headers or arbitrary query text to the log.
import exec from "k6/execution";
import encoding from "k6/encoding";
import crypto from "k6/crypto";
import { HOTSPOTS } from "./helpers.js";

// Pair by scenario-wide request ordinal, never by the VU that happened to be
// available. Both servers see the same prefix even when their rates differ.
// Keep this seed-42 schedule in sync with scripts/point_map_evidence.py.
function mapUnit(salt) {
  const phase = exec.scenario.name === "warmup" ? 0x80000000 : 0;
  let x = Math.imul(exec.scenario.iterationInTest + 1, 19349663) ^ 42 ^ phase ^ salt;
  x = Math.imul(x ^ (x >>> 16), 0x85ebca6b);
  x = Math.imul(x ^ (x >>> 13), 0xc2b2ae35);
  return ((x ^ (x >>> 16)) >>> 0) / 4294967296;
}

export function pointMapBbox(sizeDeg, salt) {
  const center = HOTSPOTS[Math.floor(mapUnit(salt) * HOTSPOTS.length)];
  // Preserve randomBbox's shared diagonal jitter and Sydney clipping. Round
  // once on the 0.0001 degree grid before projecting or encoding the extent.
  const width = Math.round(sizeDeg * 10000);
  const shift = Math.round(mapUnit(salt ^ 0x9e3779b9) * width) - width;
  const west = Math.round(center.lon * 10000) + shift;
  const south = Math.round(center.lat * 10000) + shift;
  return [west, south, Math.min(1800000, west + width), south + width]
    .map(value => (value / 10000).toFixed(4)).join(",");
}

export function pointMapFilter(id, salt) {
  if (id === "equality") return { type: "eq", field: "category", value: "park" };
  const unit = mapUnit(salt ^ 0x243f6a88);
  if (id === "range") {
    // Put both bounds halfway between the fixture's 0.01-degree readings.
    const low = Math.floor(unit * 6000) * 10 - 19995;
    return { type: "between", field: "temperature", low: low / 1000, high: (low + 10000) / 1000 };
  }
  if (id === "like") {
    return { type: "prefix", field: "feature_name", prefix: "feature_" + Math.floor(unit * 1000) };
  }
  throw new Error("Unknown point map filter: " + id);
}

export function samplePointMap(track, request, response) {
  const i = exec.scenario.iterationInTest;
  if (exec.scenario.name === "warmup" || (i >= 3 && i % 256 !== 0)) return;
  if (response.status !== 200 || !response.body) return;
  const params = {};
  const query = request.url.split("?")[1] || "";
  for (const pair of query.split("&")) {
    const fields = pair.split("=");
    const name = fields[0].toUpperCase();
    if (["BBOX", "CRS", "CQL_FILTER", "BBOXSR", "IMAGESR", "SIZE", "WIDTH", "HEIGHT"].includes(name)) {
      params[name] = decodeURIComponent(fields[1]);
    }
  }
  // Hash the exact encoded path and query sent to k6, excluding the host.
  const target = request.url.slice(request.url.indexOf("/", request.url.indexOf("://") + 3));
  const server = request.name.split(":")[0].replace(/_(wms|gsr)$/, "");
  const header = JSON.stringify({
    server, track, scenario: exec.scenario.name, iteration: i, params,
    request_sha256: crypto.sha256(target, "hex"),
  });
  // Base64 keeps a single log record parseable in both k6 text and JSON logs.
  console.log("POINT_MAP " + encoding.b64encode(header) + " " +
    crypto.sha256(response.body, "hex") + " " + encoding.b64encode(response.body));
}
