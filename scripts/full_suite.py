"""Expand the AWS comparison into runner inputs or verify an archived campaign.

Pass --verify index.json to check an archive. Paths are relative to that file.
Add --require-release to reject historical campaigns without release pins.
The optional "release" object binds geoserver_version, honua_revision,
geobench_commit and images (honua, geoserver, postgis, k6) to every run.
"benchmark", "feature" and "wms_replay" list result directories. "raster"
lists manifest files. "raster_calibration" is a {four, eight, result}
mapping to 4-CPU summary, 8-CPU summary and comparison report paths,
or a list of these mappings for disjoint subsets of the raster matrix.
GeoTIFF summaries must retain the adjacent campaign manifest and raw pairs.
"wms_calibration" lists one such mapping per window mode. WMS calibrations
need the same PNG oracles, receipt and raw CSV attempts as timings. Each entry in
"benchmark_calibration" follows that layout, with four and eight each
listing three result directories for a disjoint group of tracks.
Optional "supplemental_calibration" lists {job, vus, four, eight, result}
for all six lower-load controls. GeoTIFF products may be split into
disjoint groups at each load. Each WMS mode stays together. The primary
16-client gate still applies across all client counts. Supplemental
findings are separate.
Optional "unsupported" receipts describe explicit protocol support gaps.
"invalid_feature" optionally lists failed GSR preflight directories.
"invalid_raster" lists preflight manifests documenting pixel mismatches.
"fatal_feature" lists two independent v2 GSR smoke runs. Each must prove
a page limit violation from its raw body or show a Java heap failure
in the parcel request. Both must use the same, valid distance predicate.
These diagnostics count as neither support gaps nor valid timings.
Optional "feature_control" is the pair of complex OGC calibration
directories in order. If the repeat passes, its directory must also
be in "feature". A second failed gate with no measurements withholds
the workload. Neither attempt may be substituted for the other.
Optional "v2_ogc_work_mem_mib": 16 requires one complete replacement
complex OGC campaign, including fresh balanced calibration for both servers.
A coverage pass never authorizes publication.
"""

import argparse
import csv
import gzip
import hashlib
import itertools
import json
import math
import re
import runpy
import subprocess
import sys
import zlib
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from statistics import median
from urllib.parse import parse_qs, urlparse

import benchmark_config
import feature_evidence
import identify_tolerance
import k6_results
import paired_features
import point_map_evidence
import point_query_evidence
import raster_identity
import release_evidence
import table_total_evidence
import tile_evidence
from benchmark_findings import BenchmarkFindings, errors_explain, series_verdicts
from error_budget import MAX_EXPLICIT_ERROR_RATE
from error_disclosure import invalid_rows
from evidence_json import unique_json
from full_suite_deployment import benchmark_identity, check_benchmark_deployments
from full_suite_failures import (
    check_gsr_preflight,
    fatal_feature,
    gsr_inputs,
    invalid_feature,
    support_gap,
)
from full_suite_plan import (
    HERE,
    PLAN,
    REPETITIONS,
    REPORT,
    SERVERS,
    check_fields,
    check_isolation,
    check_v2_ogc_statistics,
    feature_id,
    feature_plan,
    inventory,
    load,
    order,
    require,
    sha256,
)
from full_suite_preflight import (
    check_query_logs,
    check_query_runtime,
    check_query_streams,
    check_v1_ogc_preflight,
    check_v2_ogc_preflight,
)
from geoserver_logging import require_geoserver_logging, verified_geoserver_logging
from geoserver_options import has_lookup_options
from point_map_evidence import MissingSamples
from raster_product_checks import HTTP_COMPLETE_CHECK, audit_file


def feature(directory, jobs, *, invalid_measurements=None, replay_workers=1, benchmarks=None):
    """Rebuild the saved feature report against the archived raw point streams."""
    manifest = feature_plan(directory, jobs)
    job = jobs[feature_id(manifest["protocol"], manifest["corpus_key"])]
    require(manifest.get("v2_ogc_work_mem_mib") == job.get("v2_ogc_work_mem_mib"),
            "feature work_mem differs from the suite index")
    spec = PLAN["feature"]
    attempts = load(directory / "attempts.json")
    expected = [(rep, server) for rep, servers in enumerate(manifest["order"], 1) for server in servers]
    require([(a["repetition"], a["server"]) for a in attempts] == expected, "attempt order or coverage mismatch")
    for attempt in attempts:
        prefix = f"pair{attempt['repetition']}-{attempt['server']}"
        if job["corpus"] == "v2":
            require(f"{prefix}/oracle-values.json" in attempt["artifact_sha256"], "missing v2 geometry oracle")
            counts = spec["v2_table_rows"]
            check_fields(load(directory / prefix / "database.json"),
                         {"table_rows": counts, "rows": sum(counts.values()), "analyzed": True})
        require(attempt["id"] == prefix and all(Path(p).parts[0] == prefix and ".." not in Path(p).parts
                                                   for p in attempt["artifact_sha256"]),
                "invalid attempt evidence path")
        require({k: r["vus"] for k, r in attempt["rows"].items()} == job["scenarios"], "scenario/VU mismatch")
    if manifest["protocol"] == "gsr":
        gsr_inputs(directory, manifest, attempts, benchmarks=benchmarks)
        for attempt in attempts:
            check_gsr_preflight(directory, manifest, attempt)
    paired_features.verify_calibrations(directory, manifest)
    map_failures = {}
    if job["id"] == "feature-wms":
        map_failures = point_map_evidence.sustained(directory, manifest, attempts)
    if manifest["protocol"] in ("ogc", "gsr"):
        check_query_runtime(directory, manifest, attempts)
        check_query_streams(directory, manifest, attempts)
        check_query_logs(directory, manifest, attempts)
    if manifest["protocol"] == "ogc":
        oracles = set()
        for attempt in attempts:
            if job["id"] == "feature-ogc-v2":
                check_v2_ogc_statistics(directory, attempt)
                oracles.add(check_v2_ogc_preflight(directory, manifest, attempt))
            else:
                oracles.add(check_v1_ogc_preflight(directory, manifest, attempt))
        require(len(oracles) == 1, "OGC ordered database answers differ across measurement attempts")
    if job["id"] == "feature-ogc-v2":
        for pattern in ("observer-*-report.json", "isolated-*-report.json"):
            for report_path in directory.glob(pattern):
                for attempt in load(report_path)["attempts"]:
                    check_v2_ogc_statistics(directory, attempt)
    # The archived JSON contains absolute paths on the original load host.
    for treatment in ("observer_off", "observer_on", "isolated_generator"):
        for i, row in enumerate(manifest["calibration"][treatment]):
            row["raw_points"] = str(directory / "calibration" / f"{treatment}-{i}-{row['sha256']}.jsonl")
    report = feature_evidence.report(directory, manifest, attempts, write=False, replay_workers=replay_workers,
                                     verify_v1_ogc=job["id"] == "feature-ogc")
    require(report == load(directory / "report.json"), "feature report differs from raw evidence")
    recording = feature_evidence.record_invalid_windows(manifest)
    if recording or feature_evidence.balanced_calibration(manifest):
        require(load(directory / "generator-probe-after.json") == load(directory / "generator-probe.json"),
                "generator identity changed during feature measurements")
    if recording:
        require(report.get("accounted") is True, f"feature evidence incomplete: {report['publication_failures']}")
    require(report["publishable"] is True or (recording and invalid_measurements is not None and report["invalid_scenarios"]),
            f"feature evidence failed: {report['publication_failures']}")
    paired_features.verify_attempts(directory, report, manifest["order"], manifest["protocol"], allow_accounted=recording)
    if invalid_rows := report.get("invalid_rows"):
        require(invalid_measurements is not None,
                f"scenarios over the explicit error budget: {sorted(row['scenario'] for row in invalid_rows)}")
        invalid_measurements.update({f"{job['id']}/{row['scenario']}": row["reasons"] for row in invalid_rows})
    if map_failures:
        require(invalid_measurements is not None, f"point map coverage mismatch: {map_failures}")
        invalid_measurements.update({f"{job['id']}/{scenario}": reasons
                                     for scenario, reasons in map_failures.items()})
    if recording and invalid_measurements is not None:
        invalid_measurements.update({f"{job['id']}/{scenario}": reasons
                                     for scenario, reasons in report["invalid_scenarios"].items()})
    return job["id"]


def check_scenarios(track, entry, rows, scenarios):
    spec = PLAN["benchmark"]
    check_fields(entry, {
        "cache_tier": "native_tile_delivery" if track in spec["native_tile_delivery"] else "baseline",
        "scenario_duration_seconds": float(spec["measurement"]), "warmup_duration_seconds": float(spec["warmup"]),
    })
    if "server_cache_tiers" in entry:
        check_fields(entry, {"server_cache_tiers": spec["native_tile_delivery"].get(track)})
    if track == "wmts":
        check_fields(entry, {"wmts_cache_policy": "warm"})
    keys = set(scenarios)
    if track == "concurrent":
        check_fields(entry, {"concurrent_levels": list(scenarios), "concurrent_workloads": list(spec["mix"]),
                             "concurrent_workload_profile": "canonical_mixed", "concurrent_mix": spec["mix"]})
        keys.update(f"workload:{vu}:{workload}" for vu in scenarios for workload in spec["mix"])
    else:
        check_fields(entry, {"vus": spec["vus"], "selected_scenarios": list(scenarios)})
    require(rows.keys() == keys, f"{track} scenario set mismatch")
    for key, metrics in rows.items():
        if metrics.get("status") == "failed":
            continue
        limit = 100 * MAX_EXPLICIT_ERROR_RATE if "explicit_errors" in metrics else 0
        require(all(math.isfinite(metrics[m]) and metrics[m] > 0 for m in ("rps", "p95"))
                and metrics.get("error_rate_pct", 0) <= limit, f"invalid metrics for {track}/{key}")


def check_schedule(summary, scenarios, spec=None):
    # The aggregate counter spans all requests, including the warmup. Each
    # subsequent phase starts only after the preceding gracefulStop.
    spec = spec or PLAN["benchmark"]
    drain = spec.get("timeout", 30)
    expected = spec["warmup"] + len(scenarios) * (spec["measurement"] + drain)
    counter = summary["metrics"]["http_reqs"]
    require(all(type(counter[k]) in (int, float) and math.isfinite(counter[k]) and counter[k] > 0
                for k in ("count", "rate")), "invalid k6 request counter")
    elapsed = counter["count"] / counter["rate"]
    require(expected - 1 <= elapsed <= expected + drain + 2,
            f"k6 elapsed time {elapsed:.2f}s inconsistent with isolated schedule ({expected}s before final drain)")
    return elapsed


def check_usage(usage, elapsed):
    # The generator polls once per second. Its SSH probe times out at 20 s,
    # with up to 3 s additional grace for the final container exit.
    samples = usage["samples"]
    require(isinstance(samples, list) and samples and usage["saturated"] is False, "missing generator headroom")
    previous = 0
    for sample in samples:
        for key in ("elapsed_seconds", "cpu_percent", "memory_percent"):
            value = sample[key]
            require(type(value) in (int, float) and math.isfinite(value) and value >= 0, "bad utilization sample")
        require(0 < sample["elapsed_seconds"] - previous <= 24, "generator sampling gap")
        previous = sample["elapsed_seconds"]
    require(elapsed - previous <= 24, "generator sampling ended early")
    for key in ("cpu_percent", "memory_percent"):
        peak = max(sample[key] for sample in samples)
        require(peak < 90 and usage[f"peak_{key}"] == peak, f"invalid generator peak {key}")


def check_raw(directory, metadata, *, raster_failures=None):
    report = load(directory / "report.json")
    check_fields(report, {"runs": 1, "valid": not raster_failures, "invalid_runs": raster_failures or {}})
    require(report["run_metadata"]["tests"] == metadata["tests"], "metadata differs from report")
    results, overall, failed_cells = REPORT["collect_results"](directory, metadata)
    require(failed_cells == report.get("failed_cells", []), "failed cells differ from raw k6 evidence")
    require(invalid_rows(results, failed_cells) == report.get("invalid_rows", []), "invalid rows differ from raw k6 evidence")
    require(results.keys() <= set(SERVERS) and {s: results.get(s, {}) for s in SERVERS} == report["results"],
            "results differ from raw k6 evidence")
    require({s: overall.get(s, {}) for s in SERVERS} == report["overall_results"], "overall results differ")
    measured = identify_tolerance.measured_unsupported(directory, metadata)
    require(report["run_metadata"].get(identify_tolerance.REPORT_KEY, {}) == measured, "unsupported tracks differ from the probes")
    names = {f"{s}-{track}-run1.json" for s in SERVERS for track in metadata["tests"] if track not in measured.get(s, {})}
    require(names == {p.name for p in directory.glob("*-run[0-9]*.json")}, "missing or extra k6 results")
    if raster_failures is None:
        for name in names:
            require(not k6_results.integrity_failures(directory / name), f"k6 failures in {name}")
    return results, failed_cells


WMS_CQL = {
    "equality": ("146.5040,-38.5760,151.5040,-33.5760", "category = 'park'"),
    "range": ("-47.8625,-24.7825,-42.8625,-19.7825", "temperature BETWEEN 24.968923912383616 AND 34.968923912383616"),
    "like": ("139.6637,35.6637,144.6637,40.6637", "feature_name LIKE 'feature_548%'"),
}


def check_filtered_wms(directory, server, entry):
    """Bind both filtered GetMap audits to the same predicates and map extents."""
    check_fields(entry, {"filter_encoding": "cql"})
    route, workspace = {
        "honua": ("/ogc/services/default/wms", "default"),
        "geoserver": ("/geoserver/wms", "geobench"),
    }[server]
    shapes = load(directory / f"{server}-response-shapes.json")
    rows = [row for row in shapes["entries"] if row["suite"] == "wms-filtered"]
    require(sorted(row["request"] for row in rows) == sorted(WMS_CQL), "missing or duplicate WMS filter audit")
    for row in rows:
        bbox, predicate = WMS_CQL[row["request"]]
        expected = {
            "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "LAYERS": f"{workspace}:bench_points",
            "STYLES": "", "CRS": "CRS:84", "BBOX": bbox, "WIDTH": "256", "HEIGHT": "256",
            "FORMAT": "image/png", "TRANSPARENT": "true", "CQL_FILTER": predicate,
        }
        url = urlparse(row["url"])
        params = parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
        require(url.scheme == "http" and url.hostname and url.path == route and not url.fragment
                and params == {k: [v] for k, v in expected.items()}, "unexpected filtered WMS request")


def benchmark_metrics(directory, track, scenario, server):
    """Read the original tagged k6 samples before display rounding."""
    raw = load(directory / f"{server}-{track}-run1.json")["metrics"]
    definition = next(d for d in REPORT["TEST_DEFINITIONS"][track]["scenarios"] if d["id"] == scenario)
    tags = {definition["tag_key"]: definition["tag_value"]}
    duration = REPORT["metric_for_tags"](raw, "http_req_duration", tags)
    requests = REPORT["metric_for_tags"](raw, "http_reqs", tags)
    require(duration and requests, f"missing k6 metrics for {track}/{scenario}/{server}")
    family = "raster" if track in PLAN["raster"]["tracks"] else "benchmark"
    if k6_results.classifies_errors(raw):
        seconds, suffix = PLAN[family]["measurement"], f"{{{definition['tag_key']}:{definition['tag_value']}}}"
        scored = REPORT["successful_metrics"](raw, tags, seconds)
        return {**scored, "rps": k6_results.scored_successes(raw, suffix) / seconds,
                "p95": REPORT["metric_for_tags"](raw, "successful_duration", tags)["p(95)"]}
    completed = requests["count"]
    if family == "raster" and "raster_drain" in raw:
        completed -= REPORT["raster_true_count"](raw, tags, "raster_drain", completed)
    rps = completed / PLAN[family]["measurement"]
    p95 = duration["p(95)"]
    require(all(math.isfinite(x) and x > 0 for x in (rps, p95)), "invalid k6 metrics")
    return {"rps": rps, "p95": p95}


def raster_latencies(directory, group, name, server):
    """Read full-precision latencies from the paired k6 files already checked by replay."""
    track, scenario = name.split("/", 1)
    require(len(group["pairs"]) == REPETITIONS, "missing GeoTIFF pairs")
    return [benchmark_metrics(directory / pair["results_dir"], track, scenario, server)["p95"]
            for pair in group["pairs"]]


def check_benchmark_log(directory, server, track, name, receipt):
    """Verify the complete k6 output on every track collected after log sealing was added."""
    if "log_sha256" not in receipt:
        runtime = load(directory / f"{server}-runtime.json")
        # Only the retained base tracks predate sealing.
        base = {"spatial-bbox", "attribute-filter", "pagination", "concurrent", "wfs-getfeature", "wfs-filtered"}
        if (track in base and runtime["geobench_dirty"] is False
                and runtime["geobench_commit"] == "c28461be9b5ad3a3949722553d3f72b5bee139ad"):
            return
        raise ValueError(f"missing log_sha256 for {name}")
    path = (directory / name).with_suffix(".log")
    require(not path.is_symlink() and path.is_file() and path.stat().st_size > 0
            and receipt["log_sha256"] == sha256(path), f"missing or changed k6 log for {name}")


def recorded_tile_tiers(directories):
    """Return the tiers that every run of a tile track recorded. Any other tier is unknown.

    benchmark() checks each declaration against the sampled headers of its run.
    """
    recorded = {}
    for directory in directories:
        for track, entry in load(directory / "benchmark-metadata.json")["tests"].items():
            if track in tile_evidence.TRACKS:
                recorded.setdefault(track, []).append(entry.get("server_cache_tiers"))
    return {track: tiers[0] for track, tiers in recorded.items() if tiers[0] and all(t == tiers[0] for t in tiers)}


@dataclass
class TrackRun:
    """One server's k6 run of a standard track."""

    directory: Path
    server: str
    track: str
    job: dict
    receipt: dict
    summary: dict

    @property
    def log(self):
        return self.directory / f"{self.server}-{self.track}-run1.log"


def scenario_suffixes(run):
    """Return the metric tag of each planned scenario of a run."""
    return {definition["id"]: f"{{{definition['tag_key']}:{definition['tag_value']}}}"
            for definition in REPORT["TEST_DEFINITIONS"][run.track]["scenarios"] if definition["id"] in run.job["scenarios"]}


def sampled_map_counts(run):
    """Count the requests of each scenario that could have been sampled, including those that never completed."""
    metrics, counts = run.summary["metrics"], {}
    for scenario, suffix in scenario_suffixes(run).items():
        observed = metrics.get("requests_started" + suffix) or metrics.get("http_reqs" + suffix)
        require(observed, f"missing {run.track} request count for {scenario}")
        counts[scenario] = observed["count"]
    return counts


def verify_samples(run, tier, findings):
    """Check every sampled map or tile and keep the map evidence for the comparison between servers."""
    if run.track in point_map_evidence.TRACKS:
        findings.map_samples[run.job["id"]][run.server] = point_map_evidence.standard(
            run.log, run.track, sampled_map_counts(run), run.server)
    if run.track in tile_evidence.TRACKS:
        tile_evidence.verify(run.log, run.server, run.track, run.job, run.receipt, run.summary, tier=tier)


def record_samples(run, tier, findings):
    """Check the samples of a run. Only a sample that an explicit error replaced may be absent, and it fails its scenario."""
    try:
        verify_samples(run, tier, findings)
    except MissingSamples as missing:
        if not errors_explain(missing, run.summary["metrics"], scenario_suffixes(run)):
            raise
        if run.track in point_map_evidence.TRACKS:
            findings.map_samples[run.job["id"]][run.server] = missing.samples
        findings.add_missing_samples(run, missing)


def benchmark(directory, jobs, cpus=None, *, findings=None):
    findings = BenchmarkFindings() if findings is None else findings
    metadata = load(directory / "benchmark-metadata.json")
    check_fields(metadata, {"runs": 1, "audit_shapes": 1})
    require(metadata["servers"] in (SERVERS, SERVERS[::-1]) and metadata["tests"], "invalid servers or tracks")
    tuning = metadata["server_tuning"]
    check_fields(tuning["honua"], {"number_matched_policy": "Exact", "wfs_number_matched_policy": "Exact", "max_concurrent_queries": 6,
                                   "max_connection_pool_size": 6, "min_connection_pool_size": 3,
                                   "adaptive_admission_enabled": False, "response_caching_enabled": False,
                                   "reuse_table_totals": False})
    check_fields(tuning["geoserver"], {"max_connections": 6, "min_connections": 3})
    verified_geoserver_logging(directory, metadata)
    generator = metadata["load_generator"]
    check_fields(generator, {"mode": "ssh", "cpus": cpus or PLAN["generator_cpus"]})
    check_isolation(generator)
    for kind in ("boot_id", "docker_id"):
        require(generator[f"sut_{kind}"] != generator[f"generator_{kind}"], f"shared {kind}")
    results, failed_cells = check_raw(directory, metadata)
    findings.add_report(results, failed_cells)
    honua = load(directory / "honua-runtime.json")["services"]["honua"]
    require(honua.get("reuse_table_totals") is False, "Honua container was not told to turn remembered table totals off")
    reuse = table_total_evidence.verify(directory, metadata)
    require(reuse["tier"] in {"baseline", benchmark_config.NOT_APPLICABLE}, reuse["reason"])
    if "wms-getfeatureinfo" in metadata["tests"]:
        require(has_lookup_options(tuning["geoserver"]["extra_java_opts"]), "GeoServer ran without the three-pixel lookup radius")
    if any(point_query_evidence.query_env(track) for track in metadata["tests"]):
        point_query_evidence.verify(metadata["tests"], honua)
    if tile_evidence.TRACKS.intersection(metadata["tests"]):
        require(honua.get("tile_settings") == tile_evidence.TILE_SETTINGS,
                "missing or incorrect Honua tile size and buffer controls")
    hashes = {f"benchmark-{track}": [] for track in metadata["tests"]}
    measured = identify_tolerance.measured_unsupported(directory, metadata)
    for server in SERVERS:
        supported = {track: entry for track, entry in metadata["tests"].items() if track not in measured.get(server, {})}
        require(results[server].keys() == supported.keys(), f"{server} track mismatch")
        for track, entry in supported.items():
            job = jobs["benchmark-" + track]
            if track in benchmark_config.GSR_TRACKS:
                require(tuning["geoserver"]["gsr_enabled"] is True, "GeoServer GSR plugin disabled")
            if track == "wms-filtered":
                check_filtered_wms(directory, server, entry)
            failed = {cell["scenario"]: cell for cell in failed_cells if (cell["server"], cell["test"]) == (server, track)}
            check_scenarios(track, entry, {**results[server][track], **failed}, job["scenarios"])
            name = f"{server}-{track}-run1.json"
            summary = load(directory / name)
            elapsed = check_schedule(summary, job["scenarios"])
            digest = sha256(directory / name)
            receipt = load(directory / "generators" / name)
            port = 8081 if server == "honua" else 8082
            check_fields(receipt, {**generator, "server": server, "suite": track, "run": 1,
                                   "endpoint": f"http://{generator['sut_host']}:{port}",
                                   "k6_status": 0, "summary_sha256": digest})
            point_query_evidence.verify_generator(track, receipt)
            check_benchmark_log(directory, server, track, name, receipt)
            record_samples(TrackRun(directory, server, track, job, receipt, summary),
                           entry.get("server_cache_tiers", {}).get(server), findings)
            check_usage(receipt["utilization"], elapsed)
            hashes[job["id"]].append(digest)
        for track in measured.get(server, {}):
            findings.unsupported[f"benchmark-{track}"].add(server)
    audit = subprocess.run([sys.executable, str(HERE / "audit-fairness.py"), "--results-dir", str(directory),
                            "--servers", ",".join(SERVERS), "--min-runs", "1", "--strict-equal-db-budget",
                            "--strict-payload-comparable"], text=True, capture_output=True, check=False)
    require(audit.returncode == 0, f"fairness audit failed: {(audit.stdout + audit.stderr)[-1000:]}")
    return metadata["servers"], hashes


def raster_scenarios(manifest):
    spec = PLAN["raster"]
    check_fields(manifest, {"source_sha256": PLAN["raster_source_sha256"], "window_mode": spec["window_mode"]})
    tracks = manifest["scenarios"]
    require(isinstance(tracks, dict) and tracks.keys() <= spec["tracks"].keys(), "unknown raster track")
    scenarios = set()
    for track, names in tracks.items():
        require(isinstance(names, list) and len(set(names)) == len(names)
                and set(names) <= set(spec["tracks"][track]), "unknown or duplicated raster product")
        scenarios.update(f"{track}/{name}" for name in names)
    require(scenarios, "empty raster manifest")
    return scenarios


def invalid_raster(path):
    manifest = load(path)
    scenarios = raster_scenarios(manifest)
    require(len(manifest["pairs"]) == 1, "expected one paired raster preflight")
    pair = manifest["pairs"][0]
    check_fields(pair, {"profile": PLAN["raster"]["profile"], "pair": 1, "servers": SERVERS})
    require(pair["vus"] in PLAN["raster"]["vus"], "unplanned raster concurrency")
    directory = path.parent / pair["results_dir"]
    require(directory.resolve().parent == path.parent.resolve(), "invalid raster result directory")
    windows = {}
    mismatches = {}

    def hashes(band):
        result = [band[key] for key in ("sample_sha256", "mask_sha256")]
        require(all(re.fullmatch("[0-9a-f]{64}", h) for h in result), "invalid pixel digest")
        return result

    for server in SERVERS:
        shape = load(directory / f"{server}-response-shapes.json")
        check_fields(shape, {"server": server})
        source = shape["raster_source"]
        check_fields(source, {"status": "verified", "source_sha256": PLAN["raster_source_sha256"]})
        seen = set()
        for entry in shape["entries"]:
            name = f"{entry['suite']}/{entry['request']}"
            require(name in scenarios and name not in seen, f"unexpected raster preflight: {name}")
            seen.add(name)
            window = source["aligned_windows"][entry["request"]]
            size = 512 if name == "cog-export/hd512" else 256
            check_fields(window, {"status": "aligned", "output_size": size})
            require(windows.setdefault(name, window) == window, f"source window differs for {name}")
            dimensions = {"width": size, "height": size}
            check_fields(entry, {"status": 200, "window_mode": "aligned", "image_format": "tiff",
                                 "raster_header_valid": True, "dimensions": dimensions,
                                 "expected_dimensions": dimensions})
            pixels = entry["decoded_pixels"]
            require(entry["bytes"] > 0 and pixels["status"] == "decoded" and len(pixels["bands"]) == 1,
                    f"invalid raster preflight image: {name}")
            if hashes(window["band"]) != hashes(pixels["bands"][0]):
                mismatches.setdefault(name, []).append(server)
        require(seen == scenarios, "missing raster preflight rows")
    require(mismatches, "no raster preflight mismatches")
    return {"job": "raster", "failed": mismatches}


def count_tiff_failures(counts, raw, server, track, isolated):
    """Use only tagged counters reconciled by audit_file, including warmups."""
    complete = raw["root_group"]["checks"][HTTP_COMPLETE_CHECK]["fails"] == 0
    for product in isolated:
        key = f"{track}/{product}", server
        for label in ("bbox_size", "warmup_product"):
            tag = "{" + label + ":" + product + "}"
            failed = raw["metrics"]["errors" + tag]["passes"]
            if complete:
                http = raw["metrics"]["http_req_failed" + tag]["passes"]
                counts[(*key, "HTTP 500 XML response")] += http
                counts[(*key, "invalid HTTP 200 TIFF response")] += failed - http
            else:
                counts[(*key, "failed TIFF request")] += failed


def raster_pair(directory, pair, hashes, *, counts=None):
    metadata = load(directory / "benchmark-metadata.json")
    require(metadata["servers"] == pair["servers"], "raster server order differs from manifest")
    for server in SERVERS:
        runtime = load(directory / f"{server}-runtime.json")
        require(isinstance(runtime, dict) and runtime.get("geobench_dirty") is False,
                f"missing or dirty GeoTIFF harness state for {server}")
    verified_geoserver_logging(directory, metadata)
    failures, reasons, deliveries, modes = {}, [], [], set()
    for server in SERVERS:
        shapes = load(directory / f"{server}-response-shapes.json")["entries"]
        for track, settings in metadata["tests"].items():
            file = directory / f"{server}-{track}-run1.json"
            digest = sha256(file)
            require(digest not in hashes, f"reused k6 result: {file}")
            hashes.add(digest)
            rows, checked, failed, messages, isolated, raw = audit_file(file, server, track, settings, shapes)
            if isolated is None:
                check_schedule(raw, settings["selected_scenarios"], PLAN["raster"])
            elif counts is not None:
                count_tiff_failures(counts, raw, server, track, isolated)
            modes.add((checked, isolated is not None))
            if messages:
                failures[file.name] = messages
            if failed:
                reasons.extend(f"pair {pair['pair']} {server} {track}/{message}" for message in failed)
            deliveries.extend(rows)
    check_raw(directory, metadata, raster_failures=failures)
    report = load(directory / "report.json")
    require(sorted(deliveries, key=lambda row: row["run"]) == report["raster_delivery"],
            "reported raster delivery differs from k6 counters")
    require(len(modes) == 1, "inconsistent TIFF digest validation within pair")
    return reasons, modes.pop()


def replay_raster(path, cpus, levels, *, counts=None, hashes=None):
    spec = PLAN["raster"]
    manifest = load(path)
    scenarios = raster_scenarios(manifest)
    check_fields(manifest, {"scenario_seconds": spec["measurement"], "warmup_seconds": spec["warmup"],
                            "timeout_seconds": spec["timeout"], "separate_drain": True})
    check_fields(manifest["generator"], {"mode": "ssh", "cpus": cpus})
    check_isolation(manifest["generator"])
    expected = [(rep, vus, order(rep + levels.index(vus)))
                for rep in range(1, REPETITIONS + 1) for vus in (levels if rep % 2 else reversed(levels))]
    require([(p["pair"], p["vus"], p["servers"]) for p in manifest["pairs"]] == expected,
            "raster repetitions or server order mismatch")
    if hashes is None:
        hashes = set()
    failures = {pair["results_dir"]: raster_pair(path.parent / pair["results_dir"], pair, hashes, counts=counts)
                for pair in manifest["pairs"]}
    modes = {mode for _, mode in failures.values()}
    require(len(modes) == 1, "inconsistent TIFF digest validation across pairs")
    checked, split = modes.pop()
    summary = runpy.run_path(str(HERE / "summarize-raster-pairs.py"))["summarize"](manifest, path.parent)
    cells, withheld = set(), {}
    for group in summary["groups"]:
        check_fields(group, {"profile": spec["profile"], "planned_pairs": REPETITIONS, "issues": []})
        global_reasons, by_product = [], {name: [] for name in scenarios}
        for pair in group["pairs"]:
            failed, _ = failures[pair["results_dir"]]
            isolated = pair.get("failed_products")
            if isolated:
                require(split and failed and isolated.keys() <= scenarios,
                        "unexpected isolated product failures")
                for name, messages in isolated.items():
                    by_product[name].extend(f"pair {pair['pair']} {message}" for message in messages)
            else:
                global_reasons.extend(failed)
            expected = ["pair report is invalid"] if failed and not isolated else []
            require(pair["issues"] == expected, f"unexplained raster pair issues: {pair['issues']}")
            require(set(pair["scenarios"]) == scenarios, "missing paired raster shapes")
        for name, row in group["scenarios"].items():
            reasons = global_reasons + by_product[name]
            cell = f"raster/{name}/vu{group['vus']}"
            cells.add(cell)
            require(len({p["scenarios"][name]["product_sha256"] for p in group["pairs"]}) == 1,
                    f"different audited raster products for {cell}")
            if reasons:
                require(row["eligible_pairs"] < REPETITIONS and "honua_over_geoserver" not in row,
                        f"failed pair was ranked for {cell}")
            else:
                require(row["eligible_pairs"] == REPETITIONS and "honua_over_geoserver" in row,
                        f"withheld raster {cell}: {row.get('withheld')}")
            if not checked:
                reasons.append("missing per-request TIFF digest validation")
            if not split:
                reasons.append("missing per-product warmups and generator bindings")
            if reasons:
                withheld[cell] = reasons
    require(cells == {f"raster/{name}/vu{vus}" for name in scenarios for vus in levels}, "raster scenario mismatch")
    return summary, frozenset(cells), withheld


def raster_request_urls(path, cells):
    """Bind each measured cell to one GeoServer request across all repetitions."""
    urls = {}
    for pair in load(path)["pairs"]:
        vu = pair["vus"]
        seen = set()
        shapes = load(path.parent / pair["results_dir"] / "geoserver-response-shapes.json")
        for entry in shapes["entries"]:
            cell = f"raster/{entry['suite']}/{entry['request']}/vu{vu}"
            url = entry["url"]
            require(cell in cells and cell not in seen and isinstance(url, str)
                    and urlparse(url).scheme in ("http", "https") and urlparse(url).netloc,
                    f"invalid GeoServer raster request for {cell}")
            seen.add(cell)
            require(urls.setdefault(cell, (vu, url)) == (vu, url), f"GeoServer request drift for {cell}")
        require(seen == {c for c in cells if c.endswith(f"/vu{vu}")}, "missing GeoServer raster request")
    require(urls.keys() == cells, "incomplete GeoServer raster requests")
    return urls


def shared_raster_requests(urls):
    """Report exact URL aliases within a load level without exposing private addresses."""
    groups = {}
    for cell, key in urls.items():
        groups.setdefault(key, []).append(cell)
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


def raster(path, jobs, *, requests=None, measurements=None):
    summary, cells, withheld = replay_raster(path, PLAN["generator_cpus"], PLAN["raster"]["vus"],
                                            hashes=measurements.k6_hashes if measurements is not None else None)
    require(cells <= {f"raster/{s}" for s in jobs["raster"]["scenarios"]}, "raster scenario mismatch")
    if measurements is not None:
        measurements.geotiff(summary, path.parent, calibration=False)
    if requests is not None:
        requests.update(raster_request_urls(path, cells))
    return cells, withheld


def check_wms_png(renderer, body, product, offset=0):
    size = renderer["WINDOWS"][product][2]
    require(body.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + size.to_bytes(4, "big") * 2)
            and body.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"), "invalid WMS PNG or dimensions")
    metrics = renderer["audit_png"](body, product, offset)
    renderer["check_pixels"](metrics)
    return metrics


def check_wms_proofs(directory, proofs, *, pixels=True):
    """Recompute the controls from the PNGs. Replay requires Pillow and NumPy."""
    require(pixels is True, "WMS pixel replay is required")
    renderer = runpy.run_path(str(HERE / "replay-wms-raster.py"))
    require(proofs.keys() == set(PLAN["wms_replay"]["products"]) | {"edge_control"}, "missing or extra WMS oracle")
    names = {f"{product}-{arm}.png" for product in proofs for arm in SERVERS}
    require({p.name for p in directory.glob("*.png")} == names, "missing or extra WMS control image")
    for product, proof in proofs.items():
        check_fields(proof, {"verdict": "Comparable", "reason": ""})
        require(proof["arms"].keys() == set(SERVERS), "missing or extra WMS server")
        for arm, metrics in proof["arms"].items():
            path = directory / f"{product}-{arm}.png"
            require(path.is_file() and not path.is_symlink(), "invalid WMS control image")
            body = path.read_bytes()
            check_fields(metrics, {"route": renderer["route"](arm, product), "status": 200, "bytes": len(body),
                                   "sha256": hashlib.sha256(body).hexdigest(), "nonopaque_pixels": 0})
            require(0 <= metrics["min_gray"] < metrics["max_gray"] <= 255
                    and 0 <= metrics["mean_error"] <= metrics["max_error"], "invalid WMS pixel statistics")
            check_fields(metrics, check_wms_png(renderer, body, product))


def check_failed_wms_body(directory, row):
    digest = row["sha256"]
    require(re.fullmatch("[0-9a-f]{64}", digest), "invalid failed WMS response digest")
    body = directory / "failed-bodies" / (digest + ".body")
    require(not body.parent.is_symlink() and not body.is_symlink() and body.is_file()
            and body.stat().st_size == row["bytes"] and sha256(body) == digest,
            "missing or modified failed WMS response body")


class WmsMovingReplay:
    """Read successful moving PNGs using only lengths and hashes from the raw ledger."""

    def __init__(self, archive, pixel_cache):
        self.archive = archive
        self.size = archive.seek(0, 2)
        self.next_byte = 0
        self.positions = {}
        self.renderer = runpy.run_path(str(HERE / "replay-wms-raster.py"))
        self.checked = pixel_cache if pixel_cache is not None else set()
        plan = PLAN["wms_replay"]
        self.limit = len(plan["products"]) * len(SERVERS) * plan["repetitions"] * plan["calibration_attempts"]

    def check(self, row, product, offset):
        digest, length = row["sha256"], row["bytes"]
        if digest not in self.positions:
            self.positions[digest] = (self.next_byte, length)
            self.next_byte += length
        start, stored = self.positions[digest]
        require(self.next_byte <= self.size and length == stored, "truncated or inconsistent WMS moving body")
        self.archive.seek(start)
        body = self.archive.read(length)
        require(len(body) == length and hashlib.sha256(body).hexdigest() == digest,
                "missing or modified WMS moving body")
        # Cache only successful checks from this verification process. A digest
        # alone is insufficient because a different pan needs its own oracle.
        key = product, offset, digest
        if key not in self.checked:
            check_wms_png(self.renderer, body, product, offset)
            if len(self.checked) < self.limit:
                self.checked.add(key)


def wms_body_archive(directory, moving):
    from contextlib import nullcontext

    path = directory / "moving-bodies.bin"
    require(not path.is_symlink(), "invalid WMS moving archive")
    if moving:
        require(path.is_file(), "missing moving-bodies.bin; WMS moving evidence is diagnostic only")
        return path.open("rb")
    require(not path.exists(), "unexpected WMS moving archive for fixed windows")
    return nullcontext()


def check_wms_attempts(path, blocks, proofs, moving, replay, spec, *, block_hashes=None, pixel_cache=None):
    if block_hashes is None:
        block_hashes = set()
    expected = replay["order"](spec["repetitions"], products=spec["products"], levels=spec["clients"])
    failed = set()
    with gzip.open(path, "rt", newline="") as stream, wms_body_archive(path.parent, moving) as archive:
        images = WmsMovingReplay(archive, pixel_cache) if moving else None
        rows = csv.DictReader(stream, strict=True)
        columns = ["repeat", "clients", "product", "arm", "worker", "request", "phase", "status", "error",
                   "start_ns", "end_ns", "headers_ns", "total_ns", "bytes", "sha256"]
        require(rows.fieldnames and sorted(rows.fieldnames) == sorted(columns), "invalid WMS attempt columns")
        for block, labels in zip(blocks, expected, strict=True):
            rep, clients, product, arm = labels
            first = (len(spec["clients"]) * (rep - 1) + spec["clients"].index(clients)) * spec["attempts"] + 1
            offsets = list(range(first, first + spec["attempts"])) if moving else []
            keys = ("repeat", "clients", "product", "arm")
            check_fields(block, {**dict(zip(keys, labels)), "offsets": offsets,
                                 "warm_attempted": spec["warm_per_client"] * clients})
            raw = list(itertools.islice(rows, spec["attempts"] + spec["warm_per_client"] * clients))
            expected_requests = {("warm", i, n + 1) for i in range(clients) for n in range(spec["warm_per_client"])}
            expected_requests.update(("measure", n % clients, n + 1) for n in range(spec["attempts"]))
            for row in raw:
                require(None not in row and None not in row.values(), "invalid WMS attempt columns")
                require(all(row[k] == str(v) for k, v in zip(keys, labels)), "misordered WMS attempts")
                for key in ("worker", "request", "start_ns", "end_ns", "total_ns", "bytes", "status"):
                    row[key] = int(row[key])
                expected_requests.remove((row["phase"], row["worker"], row["request"]))
                require(row["end_ns"] - row["start_ns"] == row["total_ns"] > 0
                        and row["bytes"] >= 0 and 0 <= row["status"] <= 599, "invalid WMS attempt")
                if row["error"]:
                    require(row["error"].strip(), "blank WMS failure")
                    check_failed_wms_body(path.parent, row)
                    failed.add(row["sha256"] + ".body")
                    continue
                row["headers_ns"] = int(row["headers_ns"])
                require(row["status"] == 200 and row["bytes"] > 0 and 0 < row["headers_ns"] <= row["total_ns"]
                        and re.fullmatch("[0-9a-f]{64}", row["sha256"]), "invalid WMS success")
                if images is not None and row["phase"] == "measure":
                    images.check(row, product, offsets[row["request"] - 1])
                else:
                    proof = proofs[product]["arms"][arm]
                    require(row["sha256"] == proof["sha256"] and row["bytes"] == proof["bytes"],
                            "fixed PNG differs from oracle")
            require(not expected_requests, "missing WMS attempts")
            check_fields(block, replay["block_metrics"](raw))
            raster_identity.register_wms_block(raw, block_hashes)
        require(next(rows, None) is None, "unexpected WMS attempts")
        if images is not None:
            require(images.next_byte == images.size, "extra WMS moving body data")
    directory = path.parent / "failed-bodies"
    require(not directory.is_symlink() and directory.exists() == bool(failed)
            and (not failed or {p.name for p in directory.iterdir()} == failed), "unexpected WMS failed body inventory")


def replay_wms(directory, cpus, *, calibration=False, control_vu=None, block_hashes=None, pixel_cache=None):
    replay = runpy.run_path(str(HERE / "replay-raster-products.py"))
    spec = PLAN["wms_replay"]
    if calibration:
        vu = max(spec["clients"]) if control_vu is None else control_vu
        spec = {**spec, "clients": [vu], "attempts": spec["calibration_attempts"]}
    summary = load(directory / "summary.json")
    require(type(summary["moving"]) is bool, "missing WMS window mode")
    check_fields(summary, {"source_sha256": PLAN["raster_source_sha256"], "repetitions": spec["repetitions"],
                           "attempts_per_block": spec["attempts"], "warm_per_client": spec["warm_per_client"],
                           "clients": spec["clients"], "resource_errors": [], "resources_after": summary["resources_before"],
                           "generator": load(directory / "generator.json")})
    settings = {**replay["GS_SETTINGS"], "EXTRA_JAVA_OPTS": "-Xms2g -Xmx2g -XX:+UseG1GC"}
    require_geoserver_logging(summary["resources_after"]["geoserver"].get("logging"))
    require(not replay["resource_errors"](summary["resources_before"], geoserver_settings=settings),
            "invalid WMS app or database budget")
    generator = summary["generator"]
    check_fields(generator, {"mode": "ssh", "cpus": cpus})
    check_isolation(generator)
    identity = generator["identity"]
    allowed = identity["available"]
    require(len(allowed) >= PLAN["generator_cpus"] and allowed == sorted(set(allowed))
            and identity["affinity"] == allowed[:cpus]
            and identity["address_space_bytes"] == generator["memory_bytes"] == 4 * 1024**3
            and identity["boot_id"] and generator["sut_boot_id"]
            and identity["boot_id"] != generator["sut_boot_id"], "WMS generator isolation or budget mismatch")
    proofs = load(directory / "oracles.json")
    check_wms_proofs(directory, proofs)
    check_fields(summary, {"edge_control": proofs["edge_control"]["verdict"]})
    blocks = load(directory / "blocks.json")
    check_wms_attempts(directory / "attempts.csv.gz", blocks, proofs, summary["moving"], replay, spec,
                       block_hashes=block_hashes, pixel_cache=pixel_cache)
    cells = replay["summarize"](blocks, proofs, [], spec["repetitions"], spec["attempts"],
                                products=spec["products"], levels=spec["clients"])
    require(cells == summary["cells"], "invalid WMS cells")
    return summary


def wms_replay(directory, jobs, *, measurements=None):
    summary = replay_wms(directory, PLAN["generator_cpus"],
                         pixel_cache=measurements.wms_pixels if measurements is not None else None,
                         block_hashes=measurements.wms_blocks if measurements is not None else None)
    if measurements is not None:
        measurements.wms(summary, load(directory / "oracles.json"), calibration=False)
    job = jobs["wms-moving" if summary["moving"] else "wms-fixed"]
    return job["id"], {f"{job['id']}/{c['product']}/vu{c['clients']}": c["withheld_reasons"]
                       for c in summary["cells"] if not c["qualified"]}


def benchmark_series(directories, jobs):
    """Check every pair of a series. Each campaign may split the standard tracks into distinct deployment groups.

    Return the measured jobs, the reasons for each withheld cell and the verdict on each cell over the error budget.
    """
    runs = {}
    found = []
    withheld = {}
    seen = set()
    for directory in directories:
        findings = BenchmarkFindings()
        servers, digests = benchmark(directory, jobs, findings=findings)
        found.append(findings)
        for job_id, hashes in digests.items():
            expected = len(SERVERS) - len(findings.unsupported[job_id])
            require(len(set(hashes)) == expected and seen.isdisjoint(hashes), f"reused k6 evidence in {job_id}")
            seen.update(hashes)
            runs.setdefault(job_id, []).append(servers)
        for job_id, samples in findings.map_samples.items():
            if samples.keys() < set(SERVERS):
                continue
            complete = samples["honua"].keys() & samples["geoserver"].keys()
            failures = point_map_evidence.edge_mismatches(
                *({name: samples[server][name] for name in complete} for server in ("honua", "geoserver")))
            for name, reason in failures.items():
                withheld.setdefault(f"{job_id}/{name}", []).append(f"pair {len(runs[job_id])}: {reason}")
    for job_id, sequence in runs.items():
        require(sequence == jobs[job_id]["orders"], f"{job_id} repetition count or server order mismatch")
    verdicts = series_verdicts(found)
    for name, verdict in verdicts.items():
        withheld.setdefault(name, []).extend(verdict["reasons"])
    return set(runs), withheld, verdicts


def measured_support_gaps(directories):
    """Return the tracks that a server cannot answer, as its own probe showed before every run of the series."""
    observed = {}
    for directory in directories:
        metadata = load(directory / "benchmark-metadata.json")
        measured = identify_tolerance.measured_unsupported(directory, metadata)
        for track in metadata["tests"]:
            found = [(server, tracks[track]) for server, tracks in measured.items() if track in tracks]
            observed.setdefault(track, []).append((directory.name, found))
    gaps = []
    for track, pairs in observed.items():
        name, found = pairs[0]
        require(all(other == found for _, other in pairs), f"the runs of {track} disagree on what a server supports")
        gaps += [{"job": f"benchmark-{track}", "server": server, "scenarios": PLAN["benchmark"]["tracks"][track],
                  "reason": reason, "receipt": f"{name}/{identify_tolerance.receipt_name(server)}"} for server, reason in found]
    return gaps


def check_calibration(report, expected, key):
    check_fields(report, {"eligible": True, "issues": []})
    rows = report["rows"]
    require(len(rows) == len(expected) and {key(row) for row in rows} == expected, "calibration coverage mismatch")
    for row in rows:
        require(row["eligible"] is True and all(type(row[k]) in (int, float) and abs(row[k]) <= 5
                                               for k in ("rps_delta_pct", "p95_delta_pct")),
                f"calibration exceeds 5% tolerance: {key(row)}")


def classify_calibration(report, expected, key):
    """Only verified, per-arm failures can explain withheld measurement cells."""
    rows = report["rows"]
    require(expected and len(rows) == len(expected) and {key(row) for row in rows} == expected,
            "calibration coverage mismatch")
    failures = [row for row in rows if row["eligible"] is False]
    require(report["eligible"] is (not failures) and len(report["issues"]) == len(failures),
            "inconsistent calibration verdict or unscoped trial issue")
    passed = [row for row in rows if row["eligible"] is True]
    check_calibration({"eligible": True, "issues": [], "rows": passed},
                      expected - {key(row) for row in failures}, key)
    return failures


def benchmark_calibration(root, groups, excluded=(), *, measurements=()):
    compare = runpy.run_path(str(HERE / "compare-benchmark-calibration.py"))["compare"]
    calibrated = {}
    expected = {(track, scenario, server) for track, scenarios in PLAN["benchmark"]["calibration"].items()
                for scenario in scenarios for server in SERVERS if track not in excluded}
    covered = set()
    failures = []
    for group in groups:
        four, eight = [[(root / name).resolve() for name in group[k]] for k in ("four", "eight")]
        require(len(four) == len(eight) == 3 and len(set(four + eight)) == 6, "need three distinct calibration pairs")
        report = compare(four, eight)
        require(report == load(root / group["result"]), "benchmark calibration differs from raw evidence")
        # compare() checks all six deployments against the first one.
        metadata = load(four[0] / "benchmark-metadata.json")
        identity = benchmark_identity(four[0], metadata)
        for probe in metadata["tests"]:
            for track in PLAN["benchmark"]["calibration_families"][probe]:
                calibrated[track] = identity
        def identity(row):
            return row["track"], row["scenario"], row["server"]
        cells = {identity(row) for row in report["rows"]}
        require(cells and covered.isdisjoint(cells), "empty or duplicated calibration group")
        failures.extend(classify_calibration(report, cells, identity))
        covered.update(cells)
    require(covered == expected, "missing or unexpected standard calibration rows")
    check_benchmark_deployments(measurements, calibrated)
    return failures


def calibration_failure_details(details, counts, cpus):
    """Attribute the paired veto only to arms with verified request failures."""
    for (product, server, kind), count in sorted(counts.items()):
        if count:
            name = {"honua": "Honua", "geoserver": "GeoServer"}[server]
            suffix = "" if count == 1 else "s"
            details.setdefault(product, []).append(f"{name} had {count} {kind}{suffix} on the {cpus}-CPU generator")


def raster_calibration(root, group, wms=False, *, control_vu=None, measurements=None):
    compare = runpy.run_path(str(HERE / "compare-raster-calibration.py"))["compare"]
    paths = [root / group[k] for k in ("four", "eight")]
    four, eight = map(load, paths)
    result = load(root / group["result"])
    report = compare(four, eight)
    check_fields(result, {**report, "inputs": [sha256(p) for p in paths]})
    details = {}
    if wms:
        spec = PLAN["wms_replay"]
        require(type(four["moving"]) is bool and four["moving"] is eight["moving"], "WMS calibration mode mismatch")
        scenarios = spec["products"]
        vu = max(spec["clients"]) if control_vu is None else control_vu
        block_hashes = measurements.wms_blocks if measurements is not None else set()
        pixel_cache = measurements.wms_pixels if measurements is not None else set()
        for path, cpus, submitted in zip(paths, (4, 8), (four, eight), strict=True):
            regenerated = replay_wms(path.parent, cpus, calibration=True, control_vu=vu, block_hashes=block_hashes,
                                     pixel_cache=pixel_cache)
            require(submitted == regenerated, f"WMS calibration differs from raw evidence: {path}")
            if measurements is not None:
                measurements.wms(regenerated, load(path.parent / "oracles.json"), calibration=True)
            counts = Counter()
            for cell in regenerated["cells"]:
                if cell["qualified"]:
                    continue
                for server, arm in cell["arms"].items():
                    errors = arm["attempted"] - arm["passed"] + arm["warm_attempted"] - arm["warm_passed"]
                    counts[cell["product"], server, "failed WMS image request"] += errors
            calibration_failure_details(details, counts, cpus)
    else:
        spec = PLAN["raster"]
        scenarios = raster_scenarios(four["manifest"])
        vu = max(spec["vus"]) if control_vu is None else control_vu
        hashes = measurements.k6_hashes if measurements is not None else set()
        for path, cpus, submitted in zip(paths, (4, 8), (four, eight), strict=True):
            manifest = path.with_name(submitted["manifest"]["campaign"] + "-manifest.json")
            counts = Counter()
            regenerated, _, withheld = replay_raster(manifest, cpus, [vu], counts=counts, hashes=hashes)
            require(submitted == regenerated, f"GeoTIFF calibration summary differs from raw evidence: {path}")
            if measurements is not None:
                measurements.geotiff(regenerated, manifest.parent, calibration=True)
            rejected = {(f"raster/{row['scenario']}/vu{row['vus']}", row["server"])
                        for row in report["rows"] if row["eligible"] is False}
            require(all((cell, arm) in rejected for cell in withheld for arm in SERVERS),
                    "invalid or unverified TIFF delivery used for calibration")
            calibration_failure_details(details, counts, cpus)
    expected = {(scenario, vu, server) for scenario in scenarios for server in SERVERS}
    failures = classify_calibration(report, expected, lambda r: (r["scenario"], r["vus"], r["server"]))
    if not wms:
        # Preserve every original veto. Also reject a pass that depends on display rounding.
        for row in report["rows"]:
            if not row["eligible"]:
                continue
            latencies = [median(raster_latencies(path.parent, trial["groups"][0], row["scenario"], row["server"]))
                         for path, trial in zip(paths, (four, eight), strict=True)]
            # An exact 5% difference is allowed, even when float subtraction rounds up.
            baseline, expanded = (Decimal(str(p)) for p in latencies)
            change = (expanded - baseline) * 100
            if abs(change) > baseline * Decimal(str(report["threshold_pct"])):
                failures.append({**row, "eligible": False, "p95_delta_pct": float(change / baseline),
                                 "display_p95_delta_pct": row["p95_delta_pct"]})
    for row in failures:
        if row["scenario"] in details:
            row["details"] = list(details[row["scenario"]])
    job = ("wms-moving" if four["moving"] else "wms-fixed") if wms else "raster"
    return job, set(scenarios), failures


def supplemental_controls(root, groups, jobs, measured, preflight_gaps, failed_measurements, *, measurements=None):
    """Independently check both lower loads, without replacing the primary calibration."""
    expected = {(name, vu): {f"{name}/{scenario}" for scenario, count in jobs[name]["scenarios"].items()
                             if count == vu and f"{name}/{scenario}" not in preflight_gaps}
                for name, levels in PLAN["supplemental_calibration"].items() for vu in levels}
    found, failures, withheld = {}, [], set()
    for group in groups:
        require(isinstance(group, dict) and group.keys() == {"job", "vus", "four", "eight", "result"},
                "invalid supplemental control entry")
        name, vu = group["job"], group["vus"]
        key = name, vu
        require(isinstance(name, str) and type(vu) is int and key in expected,
                "unexpected supplemental control")
        job, products, rejected = raster_calibration(root, group, name != "raster", control_vu=vu,
                                                    measurements=measurements)
        cells = {f"{job}/{product}/vu{vu}" for product in products}
        require(job == name and cells and cells <= expected[key] and cells <= measured
                and (name == "raster" or cells == expected[key]),
                "supplemental control mismatches measured products or load")
        seen = found.setdefault(key, set())
        require(seen.isdisjoint(cells), "duplicated supplemental control product")
        seen.update(cells)
        failures.extend({"job": job, **row} for row in rejected)
        withheld.update(f"{job}/{row['scenario']}/vu{vu}" for row in rejected)
        withheld.update(cells.intersection(failed_measurements))
    require(found == expected, "incomplete supplemental controls")
    cells = set().union(*expected.values())
    return {"supplemental_qualified_cells": sorted(cells - withheld),
            "supplemental_withheld_cells": sorted(withheld), "invalid_supplemental_calibrations": failures}


REVIEW_ERRORS = (KeyError, ValueError, TypeError, IndexError, OSError, AttributeError, ArithmeticError,
                 EOFError, RuntimeError, ImportError, subprocess.SubprocessError, csv.Error, zlib.error)
REQUIRED_INDEX_FIELDS = {"benchmark", "feature", "raster", "wms_replay", "benchmark_calibration", "raster_calibration",
                         "wms_calibration"}
DIAGNOSTIC_FIELDS = ("invalid_feature", "invalid_raster", "unsupported")
OPTIONAL_INDEX_FIELDS = {*DIAGNOSTIC_FIELDS, "fatal_feature", "supplemental_calibration", "feature_control"}


class CampaignReview:
    """Account for each planned cell of an archived campaign under exactly one verdict."""

    def __init__(self, root, index, *, replay_workers):
        self.root, self.index, self.replay_workers = root, index, replay_workers
        self.jobs = {j["id"]: j for j in inventory()["jobs"]}
        self.planned = {f"{j}/{s}" for j, job in self.jobs.items() for s in job["scenarios"]}
        self.covered, self.unsupported_cells, self.invalid_cells = set(), set(), set()
        self.untimed = {}
        self.issues, self.gaps = [], []
        self.invalid = {"invalid_feature": [], "invalid_raster": [], "fatal_feature": []}
        self.failed_measurements, self.over_budget_benchmarks = {}, {}
        self.failed_calibrations = []
        self.supplemental = {"supplemental_qualified_cells": [], "supplemental_withheld_cells": [],
                             "invalid_supplemental_calibrations": []}
        self.release, self.tile_tiers, self.measured_requests = {}, {}, {}
        self.profile = self.check_index()
        self.benchmark_dirs = [root / name for name in index["benchmark"]]
        self.raster_measurements = raster_identity.Measurements()

    def check_index(self):
        """Return the tuned OGC profile, if the index names one."""
        index, profile = self.index, {}
        if "v2_ogc_work_mem_mib" in index:
            mib = index["v2_ogc_work_mem_mib"]
            require(type(mib) is int and mib == 16, "expected v2_ogc_work_mem_mib of 16")
            require("feature_control" not in index, "tuned OGC cannot reuse legacy controls")
            profile["v2_ogc_work_mem_mib"] = mib
            self.jobs["feature-ogc-v2"] = {**self.jobs["feature-ogc-v2"], **profile}
        known = REQUIRED_INDEX_FIELDS | OPTIONAL_INDEX_FIELDS
        require(REQUIRED_INDEX_FIELDS <= index.keys() <= known | profile.keys() | {"release"},
                "invalid or incomplete index keys")
        for field in known:
            require(isinstance(index.get(field, []), (list, dict) if field == "raster_calibration" else list),
                    f"malformed {field} index")
        return profile

    def check(self, label, action, *args):
        try:
            action(*args)
        except REVIEW_ERRORS as exc:
            self.issues.append(f"{label}: {exc}")

    def cover(self, job_id):
        cells = (job_id if isinstance(job_id, frozenset)
                 else {f"{job_id}/{s}" for s in self.jobs[job_id]["scenarios"]})
        require(cells and cells <= self.planned and self.covered.isdisjoint(cells),
                f"invalid or duplicate results for {job_id}")
        self.covered.update(cells)

    def claim(self, cells, target):
        taken = self.covered | self.invalid_cells | self.unsupported_cells | self.untimed.keys()
        require(cells and cells <= self.planned and taken.isdisjoint(cells),
                "invalid or overlapping diagnostic evidence")
        target.update(cells)

    def review_release(self):
        self.release.update(release_evidence.verify(
            self.root, self.index, PLAN["raster_source_sha256"], invalid_raster))

    def review_benchmarks(self):
        measured, withheld, verdicts = benchmark_series(self.benchmark_dirs, self.jobs)
        found = measured_support_gaps(self.benchmark_dirs)
        for job_id, scenarios in {gap["job"]: gap["scenarios"] for gap in found}.items():
            self.claim({f"{job_id}/{s}" for s in scenarios}, self.unsupported_cells)
        self.gaps.extend(found)
        for job_id in measured - {gap["job"] for gap in self.gaps}:
            self.cover(job_id)
        self.failed_measurements.update({name: reasons for name, reasons in withheld.items()
                                         if name in self.planned - self.unsupported_cells})
        self.over_budget_benchmarks.update(verdicts)
        self.tile_tiers.update(recorded_tile_tiers(self.benchmark_dirs))

    def review_feature(self, source):
        self.cover(feature(self.root / source, self.jobs, invalid_measurements=self.failed_measurements,
                           replay_workers=self.replay_workers, benchmarks=self.benchmark_dirs))

    def review_raster(self, source):
        requests = {}
        self.add_raster_results(*raster(self.root / source, self.jobs, measurements=self.raster_measurements,
                                        requests=requests))
        self.measured_requests.update(requests)

    def review_wms(self, source):
        self.add_raster_results(*wms_replay(self.root / source, self.jobs, measurements=self.raster_measurements))

    def add_raster_results(self, job_id, withheld):
        self.cover(job_id)
        self.failed_measurements.update(withheld)

    def claim_feature(self, receipt, source, field):
        """Account for each scenario of a failed preflight under its own verdict."""
        def named(scenarios):
            return {f"{receipt['job']}/{s}" for s in scenarios}

        rest = receipt.get("untimed")
        if receipt["scenarios"] or not rest:
            self.claim(named(receipt["scenarios"]), self.invalid_cells)
        for gap in receipt.get("unsupported", []):
            self.claim(named(gap["scenarios"]), self.unsupported_cells)
            self.gaps.append({"job": receipt["job"], **gap, "receipt": source})
        if rest and rest["scenarios"]:
            self.claim(named(rest["scenarios"]), set())
            self.untimed.update(dict.fromkeys(named(rest["scenarios"]), rest["reason"]))
        self.invalid[field].append(receipt)

    def review_fatal_feature(self):
        sources = self.index["fatal_feature"]
        receipt = fatal_feature([self.root / path for path in sources], self.jobs, benchmarks=self.benchmark_dirs)
        self.claim_feature(receipt, sources, "fatal_feature")

    def review_repeated_controls(self):
        import feature_control_review

        original, repeat = (self.root / name for name in self.index["feature_control"])
        require(original.resolve() != repeat.resolve(), "calibration repeat must be independent")
        review = feature_control_review.review(original, repeat)
        require(review["original"]["passed"] is False, "expected a failed original calibration")
        if review["repeat"]["passed"]:
            require(repeat.resolve() in {(self.root / name).resolve() for name in self.index["feature"]},
                    "passing repeat needs its own measurements")
        else:
            require(review["repeat"]["passed"] is False, "missing calibration decision")
            self.claim({f"feature-ogc-v2/{s}" for s in self.jobs["feature-ogc-v2"]["scenarios"]}, self.invalid_cells)
        self.invalid["feature_control"] = review

    def review_diagnostic(self, source, field):
        path = self.root / source
        if field == "invalid_feature":
            self.claim_feature(invalid_feature(path, self.jobs, benchmarks=self.benchmark_dirs), source, field)
        elif field == "invalid_raster":
            receipt = invalid_raster(path)
            self.claim({f"{receipt['job']}/{name}/vu{v}" for name in receipt["failed"] for v in PLAN["raster"]["vus"]},
                       self.invalid_cells)
            self.invalid[field].append(receipt)
        else:
            receipt = support_gap(path, self.jobs, benchmarks=self.benchmark_dirs)
            self.claim({f"{receipt['job']}/{s}" for s in receipt["scenarios"]}, self.unsupported_cells)
            self.gaps.append({**receipt, "receipt": source})

    def review_standard_calibrations(self):
        excluded = {track for track, family in PLAN["benchmark"]["calibration_families"].items()
                    if all(f"benchmark-{member}/{s}" in self.unsupported_cells for member in family
                           for s in PLAN["benchmark"]["tracks"][member])}
        for row in benchmark_calibration(self.root, self.index["benchmark_calibration"], excluded,
                                         measurements=self.benchmark_dirs):
            self.failed_calibrations.append({"job": f"benchmark-{row['track']}", **row})

    def review_raster_calibrations(self, field):
        wms = field == "wms_calibration"
        groups = self.index[field]
        found = set()
        for group in groups if isinstance(groups, list) else [groups]:
            name, products, failed = raster_calibration(self.root, group, wms, measurements=self.raster_measurements)
            cells = {f"{name}/{s}" for s in self.jobs[name]["scenarios"] if s.rsplit("/", 1)[0] in products}
            require(cells and found.isdisjoint(cells), "empty or duplicated raster calibration")
            found.update(cells)
            self.failed_calibrations.extend({"job": name, **row} for row in failed)
        prefixes = ("wms-fixed/", "wms-moving/") if wms else ("raster/",)
        expected = {s for s in self.planned - self.unsupported_cells - self.invalid_cells if s.startswith(prefixes)}
        require(found == expected, "missing or unexpected raster calibration rows")

    def review_supplemental_controls(self):
        self.supplemental.update(supplemental_controls(
            self.root, self.index["supplemental_calibration"], self.jobs, self.covered,
            self.invalid_cells | self.unsupported_cells, self.failed_measurements, measurements=self.raster_measurements))

    def withhold_invalid_cells(self):
        """Withhold measured cells of a failed calibration: its family (standard) or its product (raster).

        A failed calibration never explains a missing measurement.
        """
        self.invalid_cells.update(self.failed_measurements)
        for row in self.failed_calibrations:
            if row["job"].startswith("benchmark-"):
                family = PLAN["benchmark"]["calibration_families"][row["track"]]
                prefixes = tuple(f"benchmark-{member}/" for member in family)
            else:
                prefixes = (f"{row['job']}/{row['scenario']}/",)
            self.invalid_cells.update(s for s in self.covered if s.startswith(prefixes))
        self.covered.difference_update(self.invalid_cells)

    def run(self, *, require_release):
        """Diagnostics can only claim cells that no measurement covered. Calibrations need both."""
        index = self.index
        if "release" in index:
            self.check("release", self.review_release)
        elif require_release:
            self.issues.append("release pins required")
        self.check("benchmark", self.review_benchmarks)
        for source in index["feature"]:
            self.check(f"feature {source}", self.review_feature, source)
        if self.profile and not any(name.startswith("feature-ogc-v2/") for name in self.covered):
            self.issues.append("tuned work_mem requires the measured complex OGC campaign")
        for field, action in (("wms_replay", self.review_wms), ("raster", self.review_raster)):
            for source in index[field]:
                self.check(f"{field} {source}", action, source)
        for field, action in (("fatal_feature", self.review_fatal_feature),
                              ("feature_control", self.review_repeated_controls)):
            if field in index:
                self.check(field, action)
        for field in DIAGNOSTIC_FIELDS:
            for source in index.get(field, []):
                self.check(f"{field} {source}", self.review_diagnostic, source, field)
        self.check("benchmark_calibration", self.review_standard_calibrations)
        for field in ("raster_calibration", "wms_calibration"):
            self.check(field, self.review_raster_calibrations, field)
        if "supplemental_calibration" in index:
            self.check("supplemental_calibration", self.review_supplemental_controls)
        self.withhold_invalid_cells()

    def verdict(self):
        planned, covered, issues = self.planned, self.covered, self.issues
        unaccounted = planned - covered - self.unsupported_cells - self.invalid_cells - self.untimed.keys()
        accounted = not unaccounted and not issues
        return {"complete": covered == planned and not issues, "accounted": accounted,
                "release": self.release or None, "release_verified": bool(self.release) and accounted,
                "planned": len(planned), "covered": len(covered), "missing": sorted(planned - covered),
                "unaccounted": sorted(unaccounted), "unsupported": self.gaps,
                "unsupported_cells": sorted(self.unsupported_cells),
                "untimed": dict(sorted(self.untimed.items())), "tile_cache_tiers": self.tile_tiers,
                **self.profile, **self.invalid, "invalid_cells": sorted(self.invalid_cells),
                "invalid_measurements": self.failed_measurements,
                "over_budget_benchmarks": self.over_budget_benchmarks,
                "shared_raster_requests": shared_raster_requests(self.measured_requests),
                "invalid_calibrations": self.failed_calibrations, **self.supplemental, "issues": issues}


def verify(index_path, *, replay_workers=1, require_release=False):
    index = unique_json(index_path.read_bytes(), "index")
    require(isinstance(index, dict), "expected an index object")
    review = CampaignReview(index_path.parent, index, replay_workers=replay_workers)
    review.run(require_release=require_release)
    return review.verdict()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", type=Path, metavar="INDEX")
    parser.add_argument("--require-release", action="store_true", help="reject campaigns without release pins")
    args = parser.parse_args(argv)
    if args.require_release and not args.verify:
        parser.error("--require-release needs --verify INDEX")
    if not args.verify:
        print(json.dumps(inventory(), indent=2))
        return 0
    try:
        result = verify(args.verify, require_release=args.require_release)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        result = {"complete": False, "accounted": False, "issues": [f"invalid index: {exc}"]}
    print(json.dumps(result, indent=2))
    return int(not result["complete"])


if __name__ == "__main__":
    raise SystemExit(main())
