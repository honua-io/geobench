// Only the public synthetic request parameters are recorded. Never write a
// deployment URL, credentials, headers or arbitrary query text to the log.
import exec from "k6/execution";
import encoding from "k6/encoding";
import crypto from "k6/crypto";

export function samplePointMap(request, response) {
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
  const header = JSON.stringify({scenario: exec.scenario.name, iteration: i, params});
  // Base64 keeps a single log record parseable in both k6 text and JSON logs.
  console.log("POINT_MAP " + encoding.b64encode(header) + " " +
    crypto.sha256(response.body, "hex") + " " + encoding.b64encode(response.body));
}
