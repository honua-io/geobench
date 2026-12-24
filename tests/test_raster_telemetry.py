"""Validate raster delivery counters and their reporting without an active server or k6."""

import base64
import copy
import importlib.util
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from png_fixture import transparent_png

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import raster_db_io
from raster_product_checks import audit_drain

REPORT_SPEC = importlib.util.spec_from_file_location("raster_report", ROOT / "scripts/generate-report.py")
REPORT = importlib.util.module_from_spec(REPORT_SPEC)
REPORT_SPEC.loader.exec_module(REPORT)


def tiff(endian="<", big=False, kind=4, width=256, height=256, elements=1):
    order = b"II" if endian == "<" else b"MM"

    def pack(fmt, *values):
        return struct.pack(endian + fmt, *values)

    header = order + (pack("HHHQ", 43, 8, 0, 16) if big else pack("HI", 42, 8))
    entries = []
    for tag, number in ((257, height), (256, width)):
        value = pack({3: "H", 4: "I", 16: "Q"}[kind], number)
        entry = pack("HH", tag, kind) + pack("Q" if big else "I", elements)
        entries.append(entry + value.ljust(8 if big else 4, b"\x00"))
    return header + pack("Q" if big else "H", len(entries)) + b"".join(entries) + bytes(8 if big else 4)


class K6RasterTests(unittest.TestCase):
    def test_binary_dimensions_delivery_and_measured_scenario_thresholds(self):
        cases = {}
        for endian in ("<", ">"):
            for big, kinds in ((False, (3, 4)), (True, (3, 4, 16))):
                for kind in kinds:
                    width = {3: 513, 4: 100003, 16: 2**32 + 7}[kind]
                    cases[f"{endian}/{big}/{kind}"] = tiff(endian, big, kind, width, 257), [width, 257]
        cases.update({
            "wrong byte order": (b"IM" + tiff()[2:], None),
            "wrong version": (b"II\x30\x00" + tiff()[4:], None),
            "malformed BigTIFF offset size": (b"II+\x00\x04\x00" + tiff(big=True)[6:], None),
            "ifd out of bounds": (tiff()[:4] + b"\xff" * 4 + tiff()[8:], None),
            "truncated directory": (tiff(big=True)[:-1], None),
            "zero width": (tiff(width=0), None),
            "unsafe dimension": (tiff(big=True, kind=16, height=2**53), None),
            "wrong cardinality": (tiff(elements=2), None),
            "256": (tiff(), [256, 256]),
        })
        fixtures = {name: [base64.b64encode(data).decode(), expected] for name, (data, expected) in cases.items()}
        fixtures["png"] = [base64.b64encode(transparent_png()).decode(), None]
        script = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import {createHash} from "node:crypto";

const fixtures = JSON.parse(fs.readFileSync(0, "utf8"));
function load(name, ctx) {
  const source = fs.readFileSync("src/tests/" + name + ".js", "utf8")
    .replace(/^import[\s\S]*?;\s*/gm, "").replace(/export (var|function|const) /g, "$1 ");
  vm.runInContext(source, ctx);
}
const helper = vm.createContext({__ENV: {}, ArrayBuffer, Uint8Array, DataView});
load("raster-helpers", helper);
for (const [name, [encoded, expected]] of Object.entries(fixtures)) {
  const body = Buffer.from(encoded, "base64");
  const padded = Buffer.concat([Buffer.from([9, 8, 7]), body, Buffer.from([0, 0])]);
  const view = new DataView(padded.buffer, padded.byteOffset + 3, body.length);
  for (const input of [view, Uint8Array.from(body).buffer]) {
    const dims = helper.parseTiffDimensions(input);
    assert.deepEqual(dims && [dims.width, dims.height], expected, name);
  }
}
for (const [track, format] of [["wcs", "tiff"], ["cog-export", "geotiff"], ["cog-export", "png"]]) {
  for (const server of ["honua", "geoserver"]) {
    let samples = {};
    const warnings = [];
    const yields = [];
    const execution = {scenario: {name: "", progress: 0}, vu: {idInTest: 7}};
    let response;
    let options;
    let requested;
    function Metric(name) {
      this.add = value => { (samples[name] ??= []).push(value); };
    }
    const ctx = vm.createContext({
      __ENV: {SERVER: server, WCS_SCENARIOS: "small,large", COG_EXPORT_SCENARIOS: "small,large", COG_EXPORT_FORMAT: format,
              WCS_WARMUP: "8s", COG_EXPORT_WARMUP: "8s", WCS_DURATION: "15s", COG_EXPORT_DURATION: "15s"},
      ArrayBuffer, Uint8Array, DataView, Counter: Metric, Gauge: Metric, Rate: Metric, Trend: Metric,
      crypto: {sha256: (body, encoding) => createHash("sha256").update(Buffer.from(body)).digest(encoding)},
      sleep: seconds => yields.push([seconds, samples.errors.length, samples.raster_drain.length]),
      execution, console: {warn: text => warnings.push(JSON.parse(text))},
      check: (res, checks) => {
        execution.scenario.progress = 1; // validation can cross the cutoff
        return Object.values(checks).every(check => check(res));
      },
      http: {get: (_url, config) => { options = config; return response; }},
      __VU: 1, __ITER: 0, randomBbox: () => "1,2,3,4",
      buildWcsGetCoverageRequest: (_server, params) => { requested = params; return {url: "wcs", name: "wcs"}; },
    });
    load("duration-helpers", ctx); load("raster-schedule", ctx);
    load("explicit-errors", ctx); load("response-outcome", ctx);
    load("raster-helpers", ctx); load("raster-telemetry", ctx); load(track, ctx);
    const [measuredName, measured] = Object.entries(ctx.options.scenarios).find(([, s]) => s.tags.bbox_size === "small");
    execution.scenario.name = measuredName;
    assert.ok(measured); assert.equal(ctx.options.scenarios.warmup_small.tags.bbox_size, undefined);
    const scheduled = Object.values(ctx.options.scenarios);
    assert.deepEqual(scheduled.map(s => s.startTime), ["0s", "68s", "143s", "211s"]);
    for (const i of [0, 2]) {
      const warmup = scheduled[i];
      const product = scheduled[i + 1].tags.bbox_size;
      assert.equal(warmup.tags.phase, "warmup");
      assert.equal(warmup.tags.warmup_product, product);
      assert.equal(warmup.tags.bbox_size, undefined);
      assert.equal(warmup.exec, scheduled[i + 1].exec);
      assert.equal(warmup.vus, 5);
      for (const metric of ["http_reqs", "errors", "http_req_failed"]) {
        assert.ok(ctx.options.thresholds[metric + "{warmup_product:" + product + "}"]);
      }
    }
    assert.ok(scheduled.every(s => s.gracefulStop === "60s"));
    for (const bad of ["0", "1.5", "61", "bogus"]) {
      ctx.__ENV.RASTER_TIMEOUT_SECONDS = bad;
      assert.throws(() => ctx.rasterTimeoutSeconds());
    }
    ctx.__ENV.RASTER_TIMEOUT_SECONDS = "10";
    const short = Object.values(ctx.rasterSchedule(ctx.SCENARIOS,
      {exec: () => measured.exec, vus: 1, duration: "15s", warmup: "8s"}));
    assert.deepEqual(short.map(s => s.startTime), ["0s", "18s", "43s", "61s"]);
    assert.ok(short.every(s => s.gracefulStop === "10s"));
    ctx.__ENV.GEOBENCH_RASTER_ROUTE_PROBE = "1";
    const probe = ctx.rasterSchedule(ctx.SCENARIOS, {exec: () => measured.exec});
    assert.deepEqual(Object.keys(probe), ["route_probe"]);
    assert.equal(probe.route_probe.executor, "shared-iterations");
    assert.equal(probe.route_probe.iterations, 1);
    assert.equal(probe.route_probe.exec, measured.exec);
    assert.equal(probe.route_probe.tags.bbox_size, "small");
    const thresholds = ctx.rasterThresholds(ctx.SCENARIOS);
    assert.equal(thresholds.http_reqs[0], "count==1");
    assert.equal(thresholds.raster_output_pixels[0], "count>0");
    assert.equal(thresholds.errors[0], "rate==0");
    delete ctx.__ENV.GEOBENCH_RASTER_ROUTE_PROBE;
    for (const metric of ["http_req_waiting", "http_req_receiving", "raster_output_pixels", "raster_response_body_bytes",
                          "raster_drain", "raster_drain_errors", "raster_drain_body_bytes", "raster_drain_pixels"]) {
      assert.ok(ctx.options.thresholds[metric + "{bbox_size:small}"]);
      assert.equal(ctx.options.thresholds[metric + "{bbox_size:medium}"], undefined);
    }
    const valid = Buffer.from(fixtures[format === "png" ? "png" : "256"][0], "base64");
    const wrongSize = Buffer.from(valid);
    if (format === "png") wrongSize.writeUInt32BE(512, 16);
    else wrongSize.writeUInt32LE(512, 8 + 2 + 8);
    for (const [body, status, finish] of [[valid, 200, .999], [valid, 200, 1], [wrongSize, 200, 1],
                                          [Buffer.from("ServiceException"), 200, 1], [valid, 503, 1]]) {
      execution.scenario.progress = finish;
      response = {status, headers: {"Content-Type": format === "png" ? "image/png" : "image/tiff"},
                  body: Uint8Array.from(body).buffer, timings: {duration: 2}};
      ctx[measured.exec]();
      assert.equal(options.responseType, "binary");
      assert.equal(options.timeout, "10s");
      assert.equal(options.redirects, 0);
      if (body === valid && status === 200) assert.equal(warnings.length, 0);
    }
    assert.deepEqual(samples.raster_response_body_bytes, [valid.length, valid.length, 0, 0, 0]);
    assert.deepEqual(samples.raster_output_pixels, [256 * 256, 256 * 256, 0, 0, 0]);
    assert.deepEqual(samples.errors, [false, false, true, true, true]);
    assert.deepEqual(samples.raster_drain, [false, true, true, true, true]);
    assert.deepEqual(samples.raster_drain_errors, [0, 0, 1, 1, 1]);
    assert.deepEqual(samples.raster_drain_body_bytes, [0, valid.length, 0, 0, 0]);
    assert.deepEqual(samples.raster_drain_pixels, [0, 256 * 256, 0, 0, 0]);
    assert.deepEqual(yields, [[.1,2,2], [.1,3,3], [.1,4,4], [.1,5,5]],
                     "yield after recording each late response, including failed ones");
    const expectedFormat = format === "png" ? "png" : "tiff";
    const expected = {format: expectedFormat, width: 256, height: 256};
    const measuredFailure = {event: "raster_first_failure", suite: track, server, vu: 7, scenario: measuredName,
      phase: "measured", bbox_size: "small", expected, status: 200, content_type: "image/" + expectedFormat,
      body_bytes: wrongSize.length,
      observed_dimensions: format === "png" ? {width: 512, height: 256} : {width: 256, height: 512}};
    assert.deepEqual(warnings, [measuredFailure], "only the first failed check per VU and scenario is logged");
    execution.scenario.name = "warmup_small";
    const xml = Buffer.from("<Exception>private-body</Exception>");
    response = {status: 503, headers: {"content-type": "Application/XML; private-param=1"},
      url: "https://private-host/", error: "private-transport-description", error_code: 1503,
      body: Uint8Array.from(xml).buffer, timings: {duration: 2}};
    ctx[scheduled[0].exec]();
    ctx.__ITER++;
    ctx[scheduled[0].exec]();
    assert.equal(yields.length, 4, "no cutoff yield during warmup");
    assert.equal(samples.errors.length, 7, "warmup issues one request per iteration");
    assert.equal(samples.raster_drain.length, 5, "warmup does not affect measured drain");
    assert.deepEqual(warnings.slice(1), [{event: "raster_first_failure", suite: track, server, vu: 7,
      scenario: "warmup_small", phase: "warmup", bbox_size: "small", expected, status: 503,
      content_type: "application/xml", body_bytes: xml.length, observed_dimensions: null, k6_error_code: 1503}]);
    execution.scenario.name = Object.keys(ctx.options.scenarios).find(k => ctx.options.scenarios[k].tags.bbox_size === "large");
    response = {status: 0, headers: {"Content-Type": "invalid/https://private-host/"}, error_code: 1211,
      body: null, timings: {duration: 2}};
    ctx[ctx.options.scenarios[execution.scenario.name].exec]();
    assert.equal(warnings.length, 3);
    assert.equal(warnings[2].status, 0);
    assert.equal(warnings[2].body_bytes, 0);
    assert.equal(warnings[2].content_type, null);
    assert.equal(warnings[2].observed_dimensions, null);
    assert.equal(warnings[2].k6_error_code, 1211);
    if (format !== "png") {
      const digest = ctx.crypto.sha256(valid, "hex");
      ctx.rasterDigests = {small: digest};
      execution.scenario.name = "hash_check";
      response = {status: 200, headers: {"Content-Type": "image/tiff"},
        body: Uint8Array.from(valid).buffer, timings: {duration: 2}};
      ctx[measured.exec]();
      assert.equal(samples.errors.at(-1), false);
      const altered = new Uint8Array(response.body);
      altered[altered.length - 1] ^= 1;
      ctx[measured.exec]();
      assert.equal(samples.errors.at(-1), true);
      assert.equal(samples.raster_output_pixels.at(-1), 0);
      assert.deepEqual(warnings.at(-1).observed_dimensions, {width: 256, height: 256});
      assert.equal(warnings.at(-1).expected.sha256, digest);
      assert.equal(warnings.at(-1).observed_sha256, ctx.crypto.sha256(altered, "hex"));
      assert.notEqual(warnings.at(-1).observed_sha256, digest);
      const xml = {status: 500, error_code: 1500, body: Uint8Array.from([60, 47, 62]).buffer};
      for (const [reply, media, completed] of [
          [xml, "application/xml; charset=utf-8", true], [xml, "text/html", false],
          [{...xml, body: null}, "application/xml", false],
          [{...xml, body: new ArrayBuffer(0)}, "application/xml", false],
          [{...xml, status: 503}, "application/xml", false],
          [{...xml, error_code: 1211}, "application/xml", false]]) {
        const checks = ctx.tiffChecks(reply, media, null, {id: "small"});
        assert.equal(checks["status 200 or complete HTTP 500 XML"](), completed);
        assert.equal(checks["status is 200"](), false);
        assert.equal(checks["TIFF matches preflight SHA-256"](), false);
      }
    }
    if (track === "cog-export" && server === "geoserver") {
      assert.equal(requested.format, format === "png" ? "image/png" : "GeoTIFF");
    }
  }
}
"""
        subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps(fixtures),
                       text=True, check=True, cwd=ROOT)


class RasterReportTests(unittest.TestCase):
    def summary(self):
        metrics = {
            "http_reqs": {"count": 7}, "checks": {"value": 1},
            "errors": {"value": 0}, "http_req_failed": {"value": 0},
            "http_req_duration{bbox_size:small}": {"med": 20, "p(95)": 29, "p(99)": 29.8},
            "http_reqs{bbox_size:small}": {"count": 2},
            "http_req_waiting{bbox_size:small}": {"p(95)": 19.5},
            "http_req_receiving{bbox_size:small}": {"p(95)": 3.9},
            "raster_response_body_bytes{bbox_size:small}": {"count": 60},
            "raster_output_pixels{bbox_size:small}": {"count": 2_000_000},
            "raster_response_body_bytes": {"count": 99999},
            "raster_output_pixels{phase:warmup}": {"count": 99999},
        }
        return {"metrics": metrics}

    def points(self):
        records = []
        for i in range(2):
            for metric, pair in {
                "http_req_duration": [10, 30], "http_req_waiting": [10, 20], "http_req_receiving": [2, 4],
                "raster_response_body_bytes": [20, 40], "raster_output_pixels": [1_000_000, 1_000_000],
                "http_reqs": [1, 1], "checks": [1, 1], "errors": [0, 0], "http_req_failed": [0, 0],
            }.items():
                warmup_value = pair[i] if metric in ("checks", "errors", "http_req_failed") else 99
                for tags, value in (({"bbox_size": "small"}, pair[i]),
                                    ({"bbox_size": "small", "phase": "warmup"}, warmup_value)):
                    records.append({"type": "Point", "metric": metric, "data": {"tags": tags, "value": value}})
        return records

    def test_summary_and_points_report_same_units_and_exclude_warmup(self):
        for track in ("wcs", "cog-export"):
            with self.subTest(track=track), tempfile.TemporaryDirectory() as folder:
                metadata = {"tests": {track: {"scenario_duration_seconds": 10}}}
                path = Path(folder) / f"honua-{track}-run1.json"
                expected = {"waiting_p95_ms": 19.5, "receiving_p95_ms": 3.9, "body_bytes_per_request": 30,
                            "output_pixels_per_request": 1_000_000, "output_mpix_per_second": 0.2,
                            "body_bytes_per_second": 6}
                path.write_text(json.dumps(self.summary()))
                summary, _ = REPORT.parse_result_file(path, track, metadata)
                path.write_text("\n".join(json.dumps(row) for row in self.points()))
                points, _ = REPORT.parse_result_file(path, track, metadata)
                for results in (summary, points):
                    self.assertEqual(set(results), {"small"})
                    for key, value in expected.items():
                        self.assertAlmostEqual(results["small"][key], value)
                raw = {"honua": {track: {"small": {1: summary["small"], 2: points["small"]}}}}
                raw["honua"][track]["small"][2]["body_bytes_per_request"] = 50
                aggregated = REPORT.aggregate_runs(raw)
                self.assertEqual(aggregated["honua"][track]["small"]["body_bytes_per_request"], 40)
                report = []
                REPORT.add_scenario_section(report, aggregated, ["honua", "geoserver"], track, "Raster", "Size")
                text = "\n".join(report)
                for label in ("waiting / TTFB p95 ms", "response body bytes/req", "output pixels/req", "output Mpix/s"):
                    self.assertIn(label, text)

    def test_drain_excluded_from_rates_but_retained_in_latency_and_delivery(self):
        settings = {"scenario_duration_seconds": 10, "separate_drain": True, "vus": 1}
        metadata = {"tests": {"wcs": settings}}
        summary = self.summary()
        metrics = summary["metrics"]
        tag = "{bbox_size:small}"
        for name in ("errors", "http_req_failed"):
            metrics[name + tag] = {"passes": 0, "fails": 2, "value": 0}
        points = self.points()
        for name, count in (("raster_drain", 1), ("raster_drain_errors", 0),
                            ("raster_drain_body_bytes", 40), ("raster_drain_pixels", 1_000_000)):
            for suffix in ("", tag):
                metrics[name + suffix] = ({"passes": 1, "fails": 1, "value": .5}
                                          if name == "raster_drain" else {"count": count})
            for value in (0, count):
                points.append({"type": "Point", "metric": name, "data": {"tags": {"bbox_size": "small"}, "value": value}})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "honua-wcs-run1.json"
            path.write_text(json.dumps(summary))
            rows = REPORT.raster_delivery_rows(path, "wcs")
            audit_drain(metrics, rows, settings)
            self.assertEqual(rows, [{"run": path.name, "scenario": "small", "requests": 2,
                                     "errors": 0, "http_failures": 0, "delivered_body_bytes": 60,
                                     "delivered_pixels": 2_000_000, "drained_requests": 1,
                                     "drained_errors": 0, "drained_body_bytes": 40, "drained_pixels": 1_000_000}])
            results, _ = REPORT.parse_result_file(path, "wcs", metadata)
            self.assertEqual(results["small"]["p95"], 29)
            path.write_text("\n".join(json.dumps(point) for point in points))
            streamed, _ = REPORT.parse_result_file(path, "wcs", metadata)
            for view in (results, streamed):
                row = view["small"]
                self.assertEqual(row["rps"], .1)
                self.assertEqual(row["body_bytes_per_second"], 2)
                self.assertEqual(row["output_mpix_per_second"], .1)
                self.assertEqual(row["body_bytes_per_request"], 20)
                self.assertEqual(row["waiting_p95_ms"], 19.5)

        for change in (lambda m: m.pop("raster_drain" + tag),
                       lambda m: m["raster_drain" + tag].update(fails=2),
                       lambda m: m["raster_drain"].update(value=0),
                       lambda m: m["raster_drain_pixels"].update(count=1)):
            altered = copy.deepcopy(metrics)
            change(altered)
            with self.assertRaisesRegex(ValueError, "drain"):
                audit_drain(altered, rows, settings)
        with self.assertRaisesRegex(ValueError, "drain"):
            audit_drain(metrics, rows, {})
        with self.assertRaisesRegex(ValueError, "drain"):
            REPORT.parse_k6_summary(self.summary(), "wcs", metadata)

    def test_failed_run_retains_exact_delivery_counts_without_timings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            summary = self.summary()
            summary["metrics"].update({
                "errors": {"value": 1}, "errors{bbox_size:small}": {"passes": 2, "fails": 0},
                "http_req_failed{bbox_size:small}": {"passes": 0, "fails": 2},
                "raster_response_body_bytes{bbox_size:small}": {"count": 0},
                "raster_output_pixels{bbox_size:small}": {"count": 0},
            })
            path = root / "honua-wcs-run1.json"
            path.write_text(json.dumps(summary))
            REPORT.generate_report(folder, str(root / "report.md"), 1, ["honua"])
            report = json.loads((root / "report.json").read_text())
            self.assertFalse(report["valid"])
            self.assertFalse(report["results"]["honua"])
            self.assertEqual(report["raster_delivery"], [{
                "run": path.name, "scenario": "small", "requests": 2, "errors": 2,
                "http_failures": 0, "delivered_body_bytes": 0, "delivered_pixels": 0,
            }])
            summary["metrics"]["errors{bbox_size:small}"]["passes"] = 1
            del summary["metrics"]["raster_output_pixels{bbox_size:small}"]
            path.write_text(json.dumps(summary))
            row = REPORT.raster_delivery_rows(path, "wcs")[0]
            self.assertIsNone(row["errors"])
            self.assertIsNone(row["delivered_pixels"])

    def test_missing_optional_evidence_is_not_zero_or_partial_run_median(self):
        summary = self.summary()
        del summary["metrics"]["raster_response_body_bytes{bbox_size:small}"]
        row = REPORT.parse_k6_summary(summary, "wcs")[0]["small"]
        self.assertNotIn("output_mpix_per_second", row)
        self.assertNotIn("body_bytes_per_request", row)
        self.assertEqual(row["output_pixels_per_request"], 1_000_000)
        records = self.points()
        missing = next(r for r in records if r["metric"] == "raster_output_pixels")
        records.remove(missing)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "honua-wcs-run2.json"
            path.write_text("\n".join(json.dumps(r) for r in records))
            points = REPORT.parse_k6_point_stream(path, {"tests": {"wcs": {"scenario_duration_seconds": 10}}})["small"]
        self.assertNotIn("output_pixels_per_request", points)
        self.assertNotIn("output_mpix_per_second", points)
        self.assertEqual(points["body_bytes_per_request"], 30)
        combined = REPORT.aggregate_runs({"honua": {"wcs": {"small": {1: row, 2: points}}}})["honua"]["wcs"]["small"]
        self.assertNotIn("body_bytes_per_request", combined)
        self.assertNotIn("output_pixels_per_request", combined)


class RasterDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.before = {"sample": {"at": "t1", "postmaster": "p1", "db_oid": 1, "reset": None,
                                  "tracking": True, "block_size": 8192,
                                  "database": {"blocks_read": 81, "temp_bytes": 42},
                                  "tables": {"2": {"name": "public.raster", "heap_read": 3},
                                             "3": {"name": "public.idle", "heap_read": 1}}}}
        self.after = copy.deepcopy(self.before)
        self.after["sample"]["at"] = "t2"
        self.after["sample"]["database"]["blocks_read"] = 89
        self.after["sample"]["tables"]["2"]["heap_read"] = 7

    def test_differences_hold_units_and_omit_unchanged_tables(self):
        result = raster_db_io.summarize(self.before, self.after)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["database"], {"blocks_read": 8, "temp_bytes": 0})
        self.assertEqual(result["changed_tables"], {"public.raster": {"heap_read": 4}})
        self.assertEqual(result["block_size"], 8192)

    def test_db_reset_restart_replacement_and_tracking_loss_are_unavailable(self):
        for key, value in (("postmaster", "p2"), ("db_oid", 2), ("reset", "t2"), ("block_size", 4096),
                           ("tracking", False), ("database", {"blocks_read": 80, "temp_bytes": 42})):
            with self.subTest(change=key):
                after = copy.deepcopy(self.after)
                after["sample"][key] = value
                result = raster_db_io.summarize(self.before, after)
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("database", result)
        self.assertEqual(raster_db_io.summarize(self.before, {"error": "timeout"})["status"], "unavailable")

    def test_relation_replacement_rename_or_reset_preserves_only_database_delta(self):
        for change in ("replace", "rename", "reset"):
            with self.subTest(change=change):
                after = copy.deepcopy(self.after)
                tables = after["sample"]["tables"]
                if change == "replace":
                    tables["4"] = tables.pop("2")
                elif change == "rename":
                    tables["2"]["name"] = "public.other"
                else:
                    tables["2"]["heap_read"] = 0
                result = raster_db_io.summarize(self.before, after)
                self.assertEqual(result["database"]["blocks_read"], 8)
                self.assertIn("tables_unavailable", result)
                self.assertNotIn("changed_tables", result)
