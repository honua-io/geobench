// Retain bodies during warmup. Bind the first complete measured cycle to
// them by digest without logging multi-megabyte payloads in the timed window.
// Hash the route rather than logging a deployment host or arbitrary query text.
import exec from "k6/execution";
import encoding from "k6/encoding";
import crypto from "k6/crypto";

export function sampleTile(server, track, product, request, response, cycle) {
  const i = exec.scenario.iterationInTest;
  if (i >= cycle) return;
  if (response.status !== 200 || !response.body) return;
  const headers = response.headers;
  const header = JSON.stringify({
    server, track, product, scenario: exec.scenario.name, iteration: i,
    request_sha256: crypto.sha256(request.url, "hex"),
    accept: request.headers.Accept || "",
    accept_encoding: request.headers["Accept-Encoding"] || "",
    content_type: headers["Content-Type"] || headers["content-type"] || "",
    content_encoding: headers["Content-Encoding"] || headers["content-encoding"] || "",
    gwc: headers["Geowebcache-Cache-Result"] || headers["geowebcache-cache-result"] || "",
    // Either server or a proxy can disclose a cached response in these.
    cache: [headers["Cache-Status"], headers["X-Cache"]].filter(Boolean).join(", "),
    age: headers["Age"] || "",
  });
  const body = exec.scenario.name === "warmup" ? " " + encoding.b64encode(response.body) : "";
  console.log("TILE_SAMPLE " + encoding.b64encode(header) + " " + crypto.sha256(response.body, "hex") + body);
}
