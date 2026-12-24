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
import gsr_page_gap
import identify_tolerance
import k6_results
import paired_features
import point_map_evidence
import point_query_evidence
import raster_identity
import release_evidence
import table_total_evidence
import tile_evidence
from benchmark_findings import (
    BenchmarkFindings,
    errors_explain,
    series_verdicts,
)
from error_budget import MAX_EXPLICIT_ERROR_RATE
from error_disclosure import invalid_rows
from evidence_json import unique_json
from feature_contract import (
    ARRIVAL_RATES,
    BUDGET,
    CONCURRENCY,
    CORPORA,
    DRAIN_SECONDS,
    GSR_CAPTURE_MAX_BYTES,
    MODES,
    fingerprint,
    generator_budget,
    protocol_corpus,
    request_url,
)
from feature_runtime import validate_ogc_work_mem
from geoserver_logging import require_geoserver_logging, verified_geoserver_logging
from geoserver_options import has_lookup_options
from geoserver_plugins import plugin_inventory
from point_map_evidence import MissingSamples
from raster_product_checks import HTTP_COMPLETE_CHECK, audit_file

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def load(path):
    return unique_json(path.read_text(encoding="utf-8"), "evidence")


def require(ok, message):
    if not ok:
        raise ValueError(message)


PLAN = load(ROOT / "config/full-suite.json")
REPORT = runpy.run_path(str(HERE / "generate-report.py"))
SERVERS = PLAN["servers"]
REPETITIONS = PLAN["repetitions"]


def feature_scenarios(corpus):
    requests = [r["id"] for r in load(ROOT / CORPORA[corpus])["requests"]]
    return requests + [f"mixed:vus:{n}" for n in CONCURRENCY]


def benchmark_job(track, scenarios):
    spec = PLAN["benchmark"]
    prefix = "MVT" if track == "mvt-tiles" else track.replace("-", "_").upper()
    gsr = track in benchmark_config.GSR_TRACKS
    env = {
        "SERVERS": " ".join(SERVERS), "TESTS": track, "RUNS": "1",
        # Map exports use the default visible layers. Keep v2 layers in their separate feature jobs.
        "GEOBENCH_CORPUS": "v1",
        "GEOBENCH_GENERATOR_HOST": "<generator-host>", "GEOBENCH_SUT_HOST": "<sut-host>",
        "GEOBENCH_GENERATOR_CPUS": str(PLAN["generator_cpus"]),
        "BENCHMARK_MODE": "", "HONUA_NUMBER_MATCHED_POLICY": "Exact",
        "HONUA_GSR_LAYER_ID": "0", "HONUA_STORAGE_PROFILE": "source", "HONUA_WFS_NUMBER_MATCHED_POLICY": "Exact",
        "GEOSERVER_GSR_ENABLED": str(int(gsr)), "AUDIT_SHAPES": "1",
        "STRICT_EQUAL_DB_BUDGET": "1", "STRICT_PAYLOAD_COMPARABLE": "1",
        "CACHE_TIER_DEFAULT": "baseline", "HONUA_REUSE_TABLE_TOTALS": "false",
        "RESULT_TIMESTAMP": "<campaign>",
        f"{prefix}_DURATION": f"{spec['measurement']}s", f"{prefix}_WARMUP": f"{spec['warmup']}s",
    }
    env.update(point_query_evidence.query_env(track))
    if track in tile_evidence.TRACKS:
        env.update(tile_evidence.REQUEST_ENV[track])
        env.update(HONUA_PORT="8081", GEOSERVER_PORT="8082", WMTS_CACHE_POLICY="warm", WMTS_CACHE_TIER="native_tile_delivery")
    if track == "wms-filtered":
        env["WMS_FILTERED_ENCODING"] = "cql"
    if track == "concurrent":
        env.update(CONCURRENT_LEVELS=",".join(scenarios), CONCURRENT_WORKLOADS=",".join(spec["mix"]))
        rows = {s: int(s) for s in scenarios}
    else:
        env[f"{prefix}_SCENARIOS"] = ",".join(scenarios)
        env[f"{prefix}_VUS"] = str(spec["vus"])
        rows = dict.fromkeys(scenarios, spec["vus"])
    orders = [SERVERS if i % 2 == 0 else SERVERS[::-1] for i in range(REPETITIONS)]
    return {"orders": orders, "id": f"benchmark-{track}", "runner": "benchmark", "track": track,
            "scenarios": rows, "env": env, "argv": ["scripts/run-benchmark.sh"]}


def feature_id(protocol, corpus):
    return f"feature-{protocol}" + ("-v2" if corpus == "v2" else "")


def feature_job(protocol, corpus):
    spec = PLAN["feature"]
    scenarios = feature_scenarios(corpus)
    scenarios.remove(spec["first_scenario"])
    scenarios.insert(0, spec["first_scenario"])
    rows = {s: int(s.split(":")[-1]) if s.startswith("mixed:vus:") else 10 for s in scenarios}
    argv = ["python3", "scripts/run-feature-campaign.py", "--mode", "comparison", "--protocol", protocol,
            "--servers", *SERVERS, "--compression", "identity", "--number-matched-policy", "Exact",
            "--honua-profile", spec["honua_profile"], "--seed", str(spec["seed"]), "--aws-kms-instance-profile",
            "--generator-host", "<generator-host>", "--sut-host", "<sut-host>",
            "--generator-cpus", str(PLAN["generator_cpus"]), "--scenarios", ",".join(scenarios),
            "--output", "<output>", "--calibration", "<calibration>", "--resume"]
    if corpus == "v2":
        argv.extend(["--corpus", corpus])
        if protocol == "ogc":
            argv.append("--record-invalid-windows")
    elif corpus == "v1" and protocol == "ogc":
        argv.append("--rotate-v1-controls")
    return {"id": feature_id(protocol, corpus), "runner": "feature", "protocol": protocol, "corpus": corpus,
            "scenarios": rows, "env": {}, "argv": argv}


def raster_job():
    spec = PLAN["raster"]
    rows = {f"{track}/{s}/vu{v}": v for track, names in spec["tracks"].items() for s in names for v in spec["vus"]}
    argv = ["python3", "scripts/run-raster-campaign.py", "--campaign", "<campaign>", "--profile", spec["profile"],
            "--generator-host", "<generator-host>", "--sut-host", "<sut-host>",
            "--generator-cpus", str(PLAN["generator_cpus"]), "--vus", *map(str, spec["vus"]),
            "--repetitions", str(REPETITIONS), "--duration", str(spec["measurement"]),
            "--warmup", str(spec["warmup"]), "--window-mode", spec["window_mode"],
            "--timeout", str(spec["timeout"]), "--keep-going",
            "--wcs", *spec["tracks"]["wcs"], "--export", *spec["tracks"]["cog-export"]]
    return {"id": "raster", "runner": "raster", "scenarios": rows, "env": {}, "argv": argv}


def wms_job(mode):
    spec = PLAN["wms_replay"]
    rows = {f"{p}/vu{v}": v for p in spec["products"] for v in spec["clients"]}
    argv = ["python3", "scripts/replay-wms-raster.py", "--source", "<source>", "--output", "<output>",
            "--project", "<project>", "--honua", "<honua-url>", "--geoserver", "<geoserver-url>",
            "--repeats", str(spec["repetitions"]), "--attempts", str(spec["attempts"]),
            "--clients", *map(str, spec["clients"]), "--warm-per-client", str(spec["warm_per_client"]),
            "--generator-host", "<generator-host>", "--sut-host", "<sut-host>",
            "--generator-cpus", str(PLAN["generator_cpus"]), "--retain-failed-bodies"]
    if mode == "moving":
        argv.append("--moving")
    return {"id": f"wms-{mode}", "runner": "wms_replay", "scenarios": rows,
            "repetitions": spec["repetitions"], "env": {}, "argv": argv}


def inventory():
    tracks = PLAN["benchmark"]["tracks"] | PLAN["raster"]["tracks"]
    separate = PLAN["separate_tracks"]
    require(set(tracks).isdisjoint(separate) and tracks.keys() | separate.keys() == benchmark_config.KNOWN_TRACKS,
            "Unclassified or overlapping benchmark tracks")
    require(SERVERS == ["honua", "geoserver"] and REPETITIONS == MODES["comparison"]["repetitions"],
            "Comparison requires both servers and five repetitions")
    families = PLAN["benchmark"]["calibration_families"]
    require(families.keys() == PLAN["benchmark"]["calibration"].keys()
            and sorted(itertools.chain.from_iterable(families.values())) == sorted(PLAN["benchmark"]["tracks"])
            and all(key in members for key, members in families.items()), "incomplete calibration families")
    definitions = REPORT["TEST_DEFINITIONS"]
    for track, scenarios in tracks.items():
        require(all(benchmark_config.supports_test(s, track, True) for s in SERVERS), f"Unmatched {track}")
        require(sorted(scenarios) == sorted(s["id"] for s in definitions[track]["scenarios"]),
                f"Planned scenarios differ from report definitions for {track}")
    jobs = [benchmark_job(track, scenarios) for track, scenarios in PLAN["benchmark"]["tracks"].items()]
    jobs.extend(feature_job(p, c) for p, c in PLAN["feature"]["protocols"].items())
    jobs.extend(feature_job(p, "v2") for p in PLAN["feature"]["v2_protocols"])
    jobs.append(raster_job())
    jobs.extend(wms_job(mode) for mode in PLAN["wms_replay"]["modes"])
    controls = {j["id"]: sorted(set(j["scenarios"].values()) - {16}) for j in jobs
                if j["runner"] in ("raster", "wms_replay")}
    require(PLAN["supplemental_calibration"] == controls, "incomplete lower-load controls")
    cells = sum(len(j["scenarios"]) for j in jobs)
    return {
        "servers": SERVERS, "repetitions": REPETITIONS, "cells": cells,
        "measurements": sum(len(j["scenarios"]) * j.get("repetitions", REPETITIONS) for j in jobs) * len(SERVERS),
        "jobs": jobs, "benchmark_calibration": PLAN["benchmark"]["calibration"], "calibration_families": families,
        "separate_tracks": {t: {"reason": reason, "scenarios": [s["id"] for s in definitions[t]["scenarios"]]}
                            for t, reason in separate.items()},
        "supplemental_calibration": controls,
        "separate_profiles": PLAN["separate_profiles"],
        "arrival_rate_scenarios": [f"mixed:rate:{n}" for n in ARRIVAL_RATES],
    }


def check_fields(actual, expected):
    for key, value in expected.items():
        item = actual.get(key)
        equal_type = type(item) is type(value) or (type(item) in (int, float) and type(value) in (int, float))
        require(item == value and equal_type,
                f"unexpected or missing {key}: expected {value!r}")


def check_isolation(generator):
    require(generator["generator_host"] and generator["sut_host"]
            and generator["generator_host"] != generator["sut_host"], "missing isolated generator")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def order(rep):
    return SERVERS if rep % 2 else SERVERS[::-1]


def check_v2_ogc_databases(manifest):
    """The full v2 OGC run raises shared memory equally under the original cgroup cap."""
    limits = {"cpus": str(BUDGET["cpus"]), "memory": str(BUDGET["memory_bytes"])}
    for server in SERVERS:
        service = manifest["effective_compose"][server]["services"][f"postgis-{server}"]
        check_fields(service, {"shm_size": 1024 ** 3})
        check_fields(service["deploy"]["resources"]["limits"], limits)


def check_v2_ogc_statistics(directory, attempt):
    prefix = attempt["id"]
    relative = f"{prefix}/post-load.json"
    path = directory / relative
    require(Path(prefix).name == prefix and prefix not in {"", ".."}
            and sha256(path) == attempt["artifact_sha256"][relative], "missing or altered post-load receipt")
    data = load(path)
    tables = sorted(PLAN["feature"]["v2_table_rows"])
    statement = "VACUUM (ANALYZE) " + ", ".join("public." + name for name in tables)
    expected_index = "CREATE INDEX idx_bench_parcels_category_id ON public.bench_parcels USING btree (category, id)"
    require(data["statement"] == statement and data["ready"] is True and data.get("index") == expected_index
            and 0 < data["vacuum_seconds"] <= 610 and 2 <= data["wait_seconds"] <= 300
            and data["workers"][-3:] == [0, 0, 0]
            and all(type(n) is int and n >= 0 for n in data["workers"]),
            "incomplete post-load maintenance")


def feature_plan(directory, jobs):
    """Verify the saved plan and harness before reviewing controls or timing."""
    manifest = load(directory / "campaign.json")
    job = jobs[feature_id(manifest["protocol"], manifest["corpus_key"])]
    spec = PLAN["feature"]
    check_fields(manifest, {
        **MODES["comparison"], "mode": "comparison", "servers": SERVERS,
        "corpus_key": job["corpus"],
        "corpus": protocol_corpus(load(ROOT / CORPORA[job["corpus"]]), manifest["protocol"]),
        "scenarios": list(job["scenarios"]), "honua_profile": spec["honua_profile"],
        "compression": "identity", "number_matched_policy": "Exact", "seed": spec["seed"],
        "honua_compilation": "native-aot", "budget": BUDGET, "generator_budget": generator_budget(PLAN["generator_cpus"]),
        "order": [order(i) for i in range(1, REPETITIONS + 1)],
        "validation_sample_rate": 100, "reuse_fixture": False,
    })
    require(not manifest.get("smoke"), "smoke is not a comparison")
    validate_ogc_work_mem(manifest)
    if "v2_ogc_work_mem_mib" in manifest:
        paired_features.require_design(manifest)
    if job["id"] == "feature-ogc-v2":
        check_v2_ogc_databases(manifest)
    require(manifest["managed_kms"] and manifest["snapshot_sha256"], "missing KMS or harness evidence")
    check_isolation(manifest["isolated_generator"])
    mutable = {"binding", "calibration", "owner", "host", "order", "snapshot_sha256", "fixtures"}
    require(manifest["binding"] == fingerprint({k: v for k, v in manifest.items() if k not in mutable}),
            "feature configuration fingerprint mismatch")
    runpy.run_path(str(HERE / "run-feature-campaign.py"))["verify_snapshot"](directory, manifest)
    return manifest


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


def preflight_hashes(directory, attempt, names):
    repetition = attempt["repetition"]
    require(type(repetition) is int and 1 <= repetition <= REPETITIONS and attempt["server"] in SERVERS
            and attempt["id"] == f"pair{repetition}-{attempt['server']}", "invalid preflight attempt")
    for name in names:
        relative = f"{attempt['id']}/{name}"
        path = directory / relative
        require(not path.parent.is_symlink() and not path.is_symlink() and path.is_file()
                and sha256(path) == attempt["artifact_sha256"].get(relative),
                f"missing or modified {relative}")
    return directory / attempt["id"]


def preflight_query(corpus, server, protocol, request, spec, oracle, i):
    table = spec.get("table", corpus.get("table", "bench_points"))
    fields = corpus.get("tables", {}).get(table, {}).get("fields", corpus["fields"])
    query = {k: v for k, v in request.items() if k not in ("url", "expected", "expected_count", "expected_index")}
    if "boundary_id" in spec:
        bbox = query.pop("bbox")
        require(len(bbox) == 4 and bbox[2:] == [v + 0.000001 for v in bbox[:2]], "invalid boundary probe")
    require(query == {**spec, "fields": fields}, f"unexpected {server} preflight request for {spec['id']}")
    url = urlparse(request["url"])
    require(url.scheme == "http" and url.hostname and request["url"] == request_url(
        server, protocol, request, f"{url.scheme}://{url.netloc}", corpus["limit"], corpus),
        f"incorrect {server} preflight URL for {spec['id']}")
    if oracle is not None:
        require(request["expected_index"] == i, "wrong v2 preflight oracle index")
        expected = len(oracle[i]["features"])
        require(request["expected_count"] == expected, "v2 oracle count mismatch")
    else:
        expected = len(request["expected"]["features"])
    return expected


def logged_preflight(path, server, name):
    """Require a single unambiguous k6 receipt matching the archived sidecar."""
    marker = "PREFLIGHT "
    checks = None
    with (path / f"{name}.log").open(encoding="utf-8") as stream:
        for line in stream:
            # The plain-text summary can include "{ expected_response:true }".
            # Parse JSON records even when the marker itself is escaped.
            if not re.match(r'^\s*\{\s*"', line) and marker not in line:
                continue
            entry = unique_json(line, "k6 log")
            message = entry.get("msg") if isinstance(entry, dict) else None
            if isinstance(message, str) and message.startswith(marker):
                require(checks is None, f"{name}: multiple {server} preflight receipts")
                checks = unique_json(message[len(marker):], "PREFLIGHT")
                require(isinstance(checks, list), f"{name}: invalid {server} preflight receipt")
            else:
                require(marker not in line, f"{name}: invalid {server} preflight log")
    require(checks is not None and fingerprint(checks) == fingerprint(load(path / f"{name}-preflight.json")),
            f"{name}: missing or inconsistent {server} preflight receipt")
    return checks


def check_query_logs(directory, manifest, attempts):
    """Check each measured window and pressure probe against its original console output."""
    names = ["pressure-probe"]
    names.extend(f"{scenario}-{phase}" for scenario in manifest["scenarios"]
                 for phase in ("warmup", "measurement"))
    for attempt in attempts:
        for name in names:
            path = preflight_hashes(directory, attempt, [f"{name}.log", f"{name}-preflight.json"])
            logged_preflight(path, attempt["server"], name)


def semantic_receipt(directory, attempt, corpus, protocol):
    corpus_key = f"v{corpus['version']}"
    specifications = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
    expected_ids = [r["id"] for r in specifications]
    server = attempt["server"]
    names = ["preflight.log", "preflight-input.json", "preflight-preflight.json"]
    if corpus_key == "v2":
        names.append("oracle-values.json")
    path = preflight_hashes(directory, attempt, names)
    checks = logged_preflight(path, server, "preflight")
    config = load(path / "preflight-input.json")
    check_fields(config, {"protocol": protocol, "limit": corpus["limit"], "compression": "identity",
                          "require_exact_count": protocol == "ogc"})
    requests = config["requests"] + config["preflight_requests"]
    require([r["id"] for r in checks] == expected_ids == [r["id"] for r in requests],
            f"incomplete or inconsistent {server} preflight receipt")
    failed, passed = [], []
    oracle = None
    if corpus_key == "v2":
        oracle = load(path / "oracle-values.json")
        require(config["expected_file"] == "oracle-values.json" and len(oracle) == len(requests),
                "wrong v2 preflight oracle")
    for i, (request, row, spec) in enumerate(zip(requests, checks, specifications, strict=True)):
        expected = preflight_query(corpus, server, protocol, request, spec, oracle, i)
        require(type(row["expected"]) is int and row["expected"] == expected <= request.get("limit", corpus["limit"]),
                f"missing {server} expectation for {row['id']}")
        if row["failure"]:
            require(isinstance(row["failure"], str), "missing failure reason")
            failure = {k: row.get(k) for k in ("id", "failure", "expected", "returned")}
            if protocol == "gsr" and server == "geoserver":
                answer = oracle[i] if oracle is not None else request["expected"]
                ignored = gsr_page_gap.ignored_parameters(request, row, answer, corpus["limit"])
                if ignored:
                    failure["ignored_parameters"] = list(ignored)
            failed.append(failure)
        else:
            require(row["failure"] is None and type(row["returned"]) is int and row["returned"] == expected,
                    f"invalid {server} preflight success")
            passed.append(row["id"])
    return failed, passed


def check_query_runtime(directory, manifest, attempts):
    """Bind each measured OGC and GSR fixture to its images, resource budgets and database."""
    protocol = manifest["protocol"].upper()
    images = manifest["images"]
    labels = images["honua"]["labels"]
    require(labels["honua.runtime.compilation"] == "native-aot"
            and re.fullmatch("[0-9a-f]{40}", labels["org.opencontainers.image.revision"])
            and re.fullmatch("[0-9a-f]{64}", manifest["dataset_sha256"]), f"invalid {protocol} build or dataset")
    ids = [images[role]["id"] for role in (*SERVERS, "postgis", "k6")]
    require(len(set(ids)) == len(ids) and all(re.fullmatch("sha256:[0-9a-f]{64}", value) for value in ids),
            f"invalid {protocol} images")
    probe = load(directory / "generator-probe.json")
    require(probe["k6_image_id"] == images["k6"]["id"] and probe["docker_cpus"] >= manifest["generator_budget"]["cpus"],
            f"{protocol} generator image or CPU budget differs")
    validate_database = runpy.run_path(str(HERE / "run-feature-campaign.py"))["validate_database"]
    containers, databases = set(), set()
    for attempt in attempts:
        server = attempt["server"]
        path = preflight_hashes(directory, attempt, ["runtime.json", "database.json"])
        runtime = load(path / "runtime.json")
        require(attempt["cleaned"] is True and runtime["docker_engine"] == manifest["host_identity"]["docker_engine"],
                f"invalid {protocol} fixture cleanup or Docker engine")
        services = manifest["effective_compose"][server]["services"]
        for name, role in ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6")):
            actual = runtime.get(name)
            require(isinstance(actual, dict), f"missing {protocol} runtime: {name}")
            budget = manifest["generator_budget"] if role == "k6" else BUDGET
            check_fields(actual, {"image": images[role]["id"], "cpus": budget["cpus"], "memory": budget["memory_bytes"]})
            container = actual["container"]
            require(re.fullmatch("[0-9a-f]{64}", container) and container not in containers
                    and actual.get("cpuset") == (services[name].get("cpuset") or None),
                    f"invalid or reused {protocol} container or CPU placement: {name}")
            containers.add(container)
        if server == "honua":
            require(runtime[server]["coreclr_mapped"] is False, "expected native Honua runtime")
        database = load(path / "database.json")
        require(database["analyzed"] is True and fingerprint(database) == attempt["database_fingerprint"],
                f"{protocol} database receipt differs from fixture")
        validate_database(database, manifest["corpus_key"])
        databases.add(attempt["database_fingerprint"])
    require(len(databases) == 1, f"{protocol} database fingerprints differ across measurement attempts")


def check_query_streams(directory, manifest, attempts):
    """The raw stream hashes replayed for each window must also be unique across the campaign."""
    protocol = manifest["protocol"].upper()
    seen = set()
    for server in SERVERS:
        receipt = load(directory / f"calibration-{server}.json")
        seen.update(row["sha256"] for group in paired_features.GROUPS for row in receipt[group])
    for pattern in ("observer-*-report.json", "isolated-*-report.json"):
        for report_path in directory.glob(pattern):
            for attempt in load(report_path)["attempts"]:
                seen.update(digest for name, digest in attempt["artifact_sha256"].items()
                            if name.endswith(("-warmup.jsonl", "-measurement.jsonl")))
    for attempt in attempts:
        for scenario in manifest["scenarios"]:
            for phase in ("warmup", "measurement"):
                name = f"{attempt['id']}/{scenario}-{phase}.jsonl"
                digest = attempt["artifact_sha256"].get(name)
                require(digest and digest not in seen, f"missing or reused {protocol} point stream: {name}")
                seen.add(digest)


def _checked_ogc_preflight(directory, manifest, attempt):
    """Independently verify the baseline used to check this fixture's timed k6 inputs."""
    corpus = manifest["corpus"]
    failed, _ = semantic_receipt(directory, attempt, corpus, "ogc")
    require(not failed, f"{attempt['id']}: failed measurement preflight")
    path = preflight_hashes(directory, attempt, ["oracle.json"])
    config = load(path / "preflight-input.json")
    check_ogc_preflight_input(manifest, attempt, config)
    return path, config, load(path / "oracle.json")


def check_ogc_preflight_input(manifest, attempt, config):
    corpus = manifest["corpus"]
    metadata = {k: v for k, v in corpus.items() if k != "requests"}
    check_fields(config, {**metadata, "phase": "warmup", "duration": 1, "drain": DRAIN_SECONDS,
                          "scenario": corpus["requests"][0]["id"], "vus": 1, "validation_sample_rate": 1})
    requests = config["requests"] + config["preflight_requests"]
    host = manifest["isolated_generator"]["sut_host"]
    urls = [urlparse(request["url"]) for request in requests]
    require(urls[0].port and all(url.netloc == f"{host}:{urls[0].port}" for url in urls),
            f"{attempt['id']}: incorrect measurement endpoint")


def query_oracle_fingerprint(source):
    # Ports and product routes differ. Everything else, including the boundary
    # coordinates, exact matched count and all ordered fields, must agree.
    return fingerprint({section: [{k: v for k, v in request.items() if k != "url"}
                                  for request in source[section]]
                        for section in ("requests", "preflight_requests")})


def check_v1_ogc_preflight(directory, manifest, attempt):
    _, config, source = _checked_ogc_preflight(directory, manifest, attempt)
    return check_inline_oracle(manifest, attempt, config, source)


def check_inline_oracle(manifest, attempt, config, source):
    # v1 embeds each expected page in every k6 input, without a separate values file.
    settings = {"protocol", "duration", "drain", "phase", "scenario", "vus",
                "validation_sample_rate", "require_exact_count"}
    inline = {key: value for key, value in config.items() if key not in settings}
    require(set(source) == set(manifest["corpus"]) | {"preflight_requests"}
            and fingerprint(inline) == fingerprint(source),
            f"{attempt['id']}: measurement input differs from the inline database oracle")
    return query_oracle_fingerprint(source)


def check_v2_ogc_preflight(directory, manifest, attempt):
    path, config, source = _checked_ogc_preflight(directory, manifest, attempt)
    requests = config["requests"] + config["preflight_requests"]
    values = load(path / "oracle-values.json")
    queries = source["requests"] + source["preflight_requests"]
    for request, value, query in zip(requests, values, queries, strict=True):
        expected = {k: v for k, v in request.items() if k not in ("expected_index", "expected_count")}
        require("expected" not in request and fingerprint(query) == fingerprint(dict(expected, expected=value)),
                f"{attempt['id']}: measurement input differs from the database oracle")
    return query_oracle_fingerprint(source)


def additional_failure(attempt, failed):
    """Explain a failed run with successful semantic checks without exposing raw log text."""
    if failed or attempt["status"] != "failed":
        return []
    messages = {
        "SQL trace requires executed source feature projections":
            "The SQL trace did not verify feature projections",
        "SQL trace requires executed source feature projections and source counts":
            "The SQL trace did not verify both feature projections and source counts",
        "Missing executed Honua planner-profile evidence":
            "The SQL trace did not verify the planner profile",
        "SQL trace requires a plain source count or a stored total":
            "The SQL trace did not show any source count",
        "Stored table total without a known table and database session":
            "The SQL trace stored a table total that it could not bind to a table",
        "Stored table total without an earlier count of its table on its database session":
            "The SQL trace stored a table total that it never counted",
        "Stored table total twice in one database snapshot":
            "The SQL trace stored a table total again without showing a new count",
        "SQL trace has fewer whole-table counts than unfiltered total requests for public.bench_points":
            "The SQL trace showed fewer whole-table counts than requests for a whole-table total",
        "Remembered table total in a Honua run that must not reuse totals":
            "The SQL trace showed table totals reused from the database session in a baseline run",
    }
    detail = messages.get(attempt.get("error"), "A subsequent campaign check failed")
    return [{"server": attempt["server"], "detail": detail}]


def check_geoservices_deployment(benchmarks, ids, source, *, harness=None, geoserver_jars=None):
    """Compare images and any captured extensions with every measured REST deployment."""
    if benchmarks is None:
        return  # Standalone receipt replay without a suite index.
    matched = False
    for directory in benchmarks:
        metadata = load(directory / "benchmark-metadata.json")
        if "geoservices-query" not in metadata["tests"]:
            continue
        deployment = benchmark_identity(directory, metadata)
        for server, services, image in zip(SERVERS, deployment["services"], ids, strict=True):
            require(image == services[server]["image_id"],
                    f"{server} {source} differs from measured GeoServices deployment")
            if server == "geoserver" and geoserver_jars is not None:
                require(tuple(services[server]["jar_sha256"]) == geoserver_jars,
                        "GSR JARs differ from measured GeoServices deployment")
        if harness is not None:
            require(harness["commit"] == deployment["commit"], "different GeoServices harness revision")
        matched = True
    require(matched, f"no measured GeoServices deployment for {source}")


def check_gsr_target(manifest, server, config):
    """Pin every page, including the order probe, to the same deployed service."""
    requests = config["requests"] + config["preflight_requests"]
    urls = [urlparse(r["url"]) for r in requests]
    isolated = manifest.get("isolated_generator")
    target = f"{server}:8080"
    if isolated:
        require(urls and urls[0].port, f"missing {server} GSR service port")
        target = f"{isolated['sut_host']}:{urls[0].port}"
    require(urls and all(url.scheme == "http" and url.netloc == target for url in urls),
            f"incorrect {server} GSR endpoint")


def check_gsr_preflight(directory, manifest, attempt):
    """Bind the timed input to a complete passing preflight for the scheduled corpus."""
    corpus = manifest["corpus"]
    failed, _ = semantic_receipt(directory, attempt, corpus, "gsr")
    require(not failed, f"{attempt['id']}: failed measurement preflight")
    config = load(directory / attempt["id"] / "preflight-input.json")
    metadata = {k: v for k, v in config.items() if k not in ("requests", "preflight_requests")}
    expected = {k: v for k, v in corpus.items() if k != "requests"}
    expected.update(protocol="gsr", phase="warmup", duration=1, drain=DRAIN_SECONDS, vus=1,
                    scenario=corpus["requests"][0]["id"], validation_sample_rate=1, require_exact_count=False)
    if manifest["corpus_key"] == "v2":
        expected["expected_file"] = "oracle-values.json"
    require(fingerprint(metadata) == fingerprint(expected), f"{attempt['id']}: unexpected GSR preflight settings")


def gsr_oracle(path, v2, config):
    """Reconcile both request lists with the database answers before comparing servers."""
    source = load(path / "oracle.json")
    values = load(path / "oracle-values.json") if v2 else None
    index = 0
    problem = "GSR fixture or oracle differs from preflight"
    if v2:
        require(config.get("expected_file") == "oracle-values.json" and isinstance(values, list), problem)
    for section in ("requests", "preflight_requests"):
        require(len(source[section]) == len(config[section]), problem)
        for query, request in zip(source[section], config[section], strict=True):
            answer = query["expected"]
            if v2:
                expected = {k: v for k, v in query.items() if k != "expected"}
                expected.update(expected_index=index, expected_count=len(answer["features"]))
                require(index < len(values) and fingerprint(values[index]) == fingerprint(answer), problem)
            else:
                expected = query
            require(fingerprint(request) == fingerprint(expected), problem)
            index += 1
    if v2:
        require(len(values) == index, problem)
        return sha256(path / "oracle-values.json")
    return query_oracle_fingerprint(source)


def require_gsr_logging(directory, attempt):
    """Failed preflights bypass the usual timed feature report and its logging checks."""
    failures = feature_evidence.geoserver_logging_failures(directory, attempt)
    require(not failures, "; ".join(failures))


def gsr_inputs(directory, manifest, attempts, *, benchmarks=None):
    """Require equal database answers and bind each server to the recorded diagnostic build."""
    check_fields(manifest, {"honua_compilation": "native-aot", "budget": BUDGET})
    images = manifest["images"]
    labels = images["honua"]["labels"]
    revision = labels["org.opencontainers.image.revision"]
    require(labels["honua.runtime.compilation"] == "native-aot" and re.fullmatch("[0-9a-f]{40}", revision)
            and re.fullmatch("[0-9a-f]{64}", manifest["dataset_sha256"]), "invalid GSR build or dataset")
    ids = tuple(images[server]["id"] for server in SERVERS)
    require(len(set(ids)) == 2 and all(re.fullmatch("sha256:[0-9a-f]{64}", value) for value in ids),
            "invalid GSR server images")
    inventories = {paired_features.plugin_identity(directory, attempt, "gsr")[1]
                   for attempt in attempts if attempt["server"] == "geoserver"}
    require(len(inventories) == 1, "missing or inconsistent GSR JAR inventories")
    jars = inventories.pop()
    if benchmarks is not None:
        require(isinstance(manifest.get("harness"), dict), "missing GSR harness")
        check_geoservices_deployment(benchmarks, ids, "GSR campaign", harness=manifest["harness"], geoserver_jars=jars)
    validate_database = runpy.run_path(str(HERE / "run-feature-campaign.py"))["validate_database"]
    fixtures = set()
    for attempt in attempts:
        server = attempt["server"]
        v2 = manifest["corpus_key"] == "v2"
        names = ["runtime.json", "database.json", "oracle.json", "preflight-input.json"]
        if v2:
            names.append("oracle-values.json")
        path = preflight_hashes(directory, attempt, names)
        require_gsr_logging(directory, attempt)
        runtime = load(path / "runtime.json")[server]
        check_fields(runtime, {"image": images[server]["id"], "cpus": BUDGET["cpus"], "memory": BUDGET["memory_bytes"]})
        require(attempt["cleaned"] is True and re.fullmatch("[0-9a-f]{64}", runtime["container"])
                and re.fullmatch("[0-9a-f]{64}", attempt["database_fingerprint"]), "invalid GSR runtime")
        if server == "honua":
            require(runtime["coreclr_mapped"] is False, "expected native Honua runtime")
        database = load(path / "database.json")
        require(isinstance(database, dict) and database.get("analyzed") is True
                and fingerprint(database) == attempt["database_fingerprint"],
                "GSR fixture or oracle differs from database receipt")
        validate_database(database, manifest["corpus_key"])
        if v2:
            counts = PLAN["feature"]["v2_table_rows"]
            check_fields(database, {"table_rows": counts, "rows": sum(counts.values())})
        config = load(path / "preflight-input.json")
        check_gsr_target(manifest, server, config)
        fixtures.add((attempt["database_fingerprint"], gsr_oracle(path, v2, config)))
    require(len(fixtures) == 1, "different GSR fixture or oracle")
    return ids, revision, manifest["dataset_sha256"], fixtures.pop(), jars


def invalid_feature(directory, jobs, *, benchmarks=None):
    """Replay both semantic preflight receipts and separate paired page gaps from other mismatches."""
    manifest = load(directory / "campaign.json")
    require("v2_ogc_work_mem_mib" not in manifest, "tuned OGC requires a measured feature campaign")
    protocol = manifest["protocol"]
    require(protocol == "gsr", "invalid_feature is limited to GSR preflight diagnostics")
    corpus_key = manifest["corpus_key"]
    job = jobs[feature_id(protocol, corpus_key)]
    corpus = protocol_corpus(load(ROOT / CORPORA[job["corpus"]]), protocol)
    check_fields(manifest, {"servers": SERVERS, "corpus_key": job["corpus"], "corpus": corpus,
                            "number_matched_policy": "Exact", "compression": "identity"})
    attempts = [a for a in load(directory / "attempts.json") if a["repetition"] == 1]
    require(sorted(a["server"] for a in attempts) == sorted(SERVERS), "missing paired preflight")
    gsr_inputs(directory, manifest, attempts, benchmarks=benchmarks)
    result = {"job": job["id"], "failures": {}, "passed_requests": {}, "additional_failures": []}
    limits = directory / "diagnostic-limits.json"
    if limits.exists():
        result["limits"] = load(limits)
        maximum = result["limits"]["geoserver_max_features"]
        require(type(maximum) is int and maximum > max(r.get("limit", corpus["limit"]) for r in corpus["requests"]),
                "diagnostic server cap must exceed every requested page")
    for attempt in attempts:
        server = attempt["server"]
        failed, passed = semantic_receipt(directory, attempt, corpus, protocol)
        if failed:
            require(attempt["status"] == "failed", "invalid failure status")
            result["failures"][server] = failed
        result["passed_requests"][server] = passed
        result["additional_failures"].extend(additional_failure(attempt, failed))
    require(result["failures"], "no failed feature preflight")
    # Neither an error nor one server's response can establish a gap on its own.
    gap = {row["id"]: row["ignored_parameters"] for row in result["failures"].get("geoserver", [])
           if "ignored_parameters" in row and row["id"] in result["passed_requests"]["honua"]}
    unverified = any(row["server"] == "honua" for row in result["additional_failures"])
    withheld = unverified or (gap and "honua" in result["failures"])
    if withheld:
        gap = {}  # A server that failed its own checks cannot establish a gap in the other.
    ids = {row["id"] for rows in result["failures"].values() for row in rows} - gap.keys()
    result["mandatory_ordering_failure"] = gsr_page_gap.ORDER_PROBE in ids
    if withheld:
        result["scenarios"] = list(job["scenarios"])
        return result
    explanation = "Both servers passed this request. The campaign stopped before timing"
    result.update(gsr_exclusions(directory, attempts, job, corpus, gap, ids, explanation))
    return result


def gsr_exclusions(directory, attempts, job, corpus, gap, invalid, explanation):
    """Scope each verdict to its own requests. Without a gap, unaffected rows stay unaccounted for.

    The gap maps each request with paired evidence to the parameters it showed were ignored.
    """
    def ignored(scenario):
        requests = corpus["mixed"] if scenario.startswith("mixed:") else [scenario]
        return {name for request in requests for name in gap.get(request, ())}

    groups = gsr_page_gap.split_scenarios(job["scenarios"], corpus["mixed"], gap.keys(), invalid)
    result = {"scenarios": groups["invalid"]}
    if gap:
        geoserver = next(a for a in attempts if a["server"] == "geoserver")
        version = paired_features.plugin_identity(directory, geoserver, "gsr")[0]["gs-gsr"]
        result["unsupported"] = [
            {"scenarios": scenarios, "server": "geoserver", "reason": gsr_page_gap.reason(version, names)}
            for names, scenarios in gsr_page_gap.by_parameters(groups["unsupported"], ignored).items()]
        result["untimed"] = {"scenarios": groups["unaffected"], "reason": explanation}
    return result


def gsr_failed_preflight(directory, manifest, attempt, corpus, *, captured=False):
    check_fields(attempt, {"server": "geoserver", "repetition": 1, "status": "failed", "rows": {},
                           "cleaned": True})
    names = ["runtime.json", "oracle-values.json", "preflight-input.json"]
    if captured:
        check_fields(attempt, {"error": "GSR page retained for offline validation before k6"})
        names.extend(["gsr-page.body", "gsr-page.json"])
    else:
        check_fields(attempt, {"error": "Missing semantic preflight receipt"})
        names.extend(["preflight.log", "geoserver-container.log"])
    path = preflight_hashes(directory, attempt, names)
    require_gsr_logging(directory, attempt)
    require(not (path / "preflight-preflight.json").exists(), "use semantic preflight evidence when available")
    runtime = load(path / "runtime.json")["geoserver"]
    check_fields(runtime, {"image": manifest["images"]["geoserver"]["id"], "cpus": 4, "memory": 4 * 1024**3})
    require(re.fullmatch(r"[0-9a-f]{64}", runtime["container"]), "missing fresh GeoServer identity")
    config = load(path / "preflight-input.json")
    check_gsr_target(manifest, "geoserver", config)
    check_fields(config, {"protocol": "gsr", "tables": manifest["corpus"]["tables"], "limit": 100,
                          "compression": "identity", "vus": 1, "expected_file": "oracle-values.json",
                          "require_exact_count": False})
    requests = config["requests"] + config["preflight_requests"]
    specs = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
    require([r["id"] for r in requests] == [r["id"] for r in specs], "must attempt the entire GSR preflight")
    oracle = load(path / "oracle-values.json")
    require(len(oracle) == len(specs) and oracle[0]["matched"] > 100 and len(oracle[0]["features"]) == 100,
            "missing v2 parcel oracle")
    for i, (request, spec) in enumerate(zip(requests, specs, strict=True)):
        preflight_query(manifest["corpus"], "geoserver", "gsr", request, spec, oracle, i)
    first = requests[0]
    return path, runtime, first, oracle[0]["matched"]


def gsr_page_failure(directory, manifest, attempt, corpus):
    """Count the uncapped response offline, independently of the generator's memory limit."""
    path, runtime, first, matched = gsr_failed_preflight(directory, manifest, attempt, corpus, captured=True)
    body = path / "gsr-page.body"
    receipt = load(path / "gsr-page.json")
    check_fields(receipt, {"url": first["url"], "status": 200, "encoding": "identity", "bytes": body.stat().st_size})
    require(receipt["bytes"] <= GSR_CAPTURE_MAX_BYTES, "invalid GSR capture size")
    features = load(body).get("features")
    require(isinstance(features, list) and 100 < len(features) <= matched
            and all(isinstance(f, dict) and isinstance(f.get("attributes"), dict)
                    and isinstance(f.get("geometry"), dict) for f in features),
            "expected a complete oversized GSR feature page")
    return {"container": runtime["container"], "time": receipt["time"], "matched": matched,
            "expected": 100, "returned": len(features), "request": first["id"],
            "failure": "resultRecordCount exceeded"}


def gsr_heap_failure(directory, manifest, attempt, corpus):
    """A failed setup, timeout by itself, or unrelated JVM error is inconclusive."""
    path, runtime, first, matched = gsr_failed_preflight(directory, manifest, attempt, corpus)
    logs = [unique_json(line, "preflight") for line in (path / "preflight.log").read_text().splitlines() if line.strip()]
    require(not any(entry.get("msg", "").startswith("PREFLIGHT ") for entry in logs),
            "unexpected semantic preflight receipt in GSR heap failure")
    timeout = [entry for entry in logs if entry.get("msg") == "Request Failed"
               and entry.get("error") == f'Get "{first["url"]}": request timeout']
    require(len(timeout) == 1, "missing parcel timeout from k6")
    trace = (path / "geoserver-container.log").read_text()
    require(re.search(r"java\.lang\.OutOfMemoryError: Java heap space\n(?:\s*at [^\n]+\n){0,20}"
                      r"\s*at org\.geoserver\.gsr\.(?:api\.map\.QueryController\.query|translate\.feature\.FeatureEncoder\.feature)\(",
                      trace), "missing GeoServer GSR heap failure")
    return {"container": runtime["container"], "time": timeout[0]["time"], "matched": matched,
            "expected": 100, "request": first["id"], "failure": "java.lang.OutOfMemoryError: Java heap space"}


def fatal_feature(directories, jobs, *, benchmarks=None):
    """Retain the scope of a mandatory preflight failure without attributing every request to the crash."""
    require(len(directories) == 2, "need two independent GSR parcel failures")
    job = jobs["feature-gsr-v2"]
    corpus = protocol_corpus(load(ROOT / CORPORA["v2"]), "gsr")
    runs = []
    additional = []
    owners = set()
    inputs = set()
    for i, directory in enumerate(directories):
        manifest = load(directory / "campaign.json")
        check_fields(manifest, {"servers": SERVERS, "corpus_key": "v2", "protocol": "gsr", "mode": "diagnostic",
                                "smoke": True, "compression": "identity", "number_matched_policy": "Exact",
                                "reuse_fixture": False, "repetitions": 1, "honua_compilation": "native-aot",
                                "budget": BUDGET})
        require(manifest["corpus"] == corpus and not (directory / "diagnostic-limits.json").exists(),
                "unmatched or capped GSR diagnostic")
        attempts = load(directory / "attempts.json")
        require([a["server"] for a in attempts] == SERVERS, "expected exactly one paired GSR attempt")
        honua, geoserver = attempts
        if manifest.get("capture_gsr_page") is True:
            runs.append(gsr_page_failure(directory, manifest, geoserver, corpus))
        else:
            runs.append(gsr_heap_failure(directory, manifest, geoserver, corpus))
        owners.add(manifest["owner"])
        inputs.add(gsr_inputs(directory, manifest, attempts, benchmarks=benchmarks))
        failed, passed = semantic_receipt(directory, honua, corpus, "gsr")
        check_fields(honua, {"repetition": 1})
        require(honua["status"] in {"failed", "passed"} and (not failed or honua["status"] == "failed"),
                "inconsistent Honua preflight result")
        additional.extend(additional_failure(honua, failed))
        if i == 0:
            first_checks = (failed, passed)
        else:
            require(first_checks == (failed, passed), "inconsistent Honua preflight checks")
    require(len(owners) == 2 and len({r["container"] for r in runs}) == 2 and len({r["time"] for r in runs}) == 2
            and len(inputs) == 1, "GSR failures must use distinct containers and the same fixture and image")
    result = {"job": job["id"], "server": "geoserver", "failures": runs, "scenarios": list(job["scenarios"]),
              "honua_failures": failed, "honua_passed_requests": passed, "additional_failures": additional}
    gap = {} if failed or additional else gsr_captured_gap(runs, passed)
    if gap:
        explanation = (f"GeoServer never received this request. Its preflight stopped at {runs[0]['request']}, "
                       "so a gap here would only be inferred from that request")
        result.update(gsr_exclusions(directory, attempts, job, corpus, gap, set(), explanation))
    return result


def gsr_captured_gap(runs, passed):
    """Pair two captured pages with the other server's passing check of the same request.

    The captures say nothing about requests that GeoServer never received.
    """
    probe = runs[0]["request"]
    if probe in passed and all(run["request"] == probe and run.get("returned") == run["matched"] for run in runs):
        return {probe: ("resultRecordCount",)}
    return {}


def rejects_pbf_format(data):
    """Only an unqualified format rejection can cover pages beyond the probe."""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict) or type(error.get("code")) is not int or error["code"] not in (400, 406, 415, 501):
        return False
    details = error.get("details", [])
    if not isinstance(details, list) or data.keys() != {"error"} or error.keys() - {"code", "message", "details"}:
        return False
    rejection = r"(?:(?:output )?format ['\"]?pbf['\"]?|pbf(?: (?:output )?format)?) (?:is )?(?:not supported|unsupported)\.?"
    explicit = False
    for text in [error.get("message", ""), *details]:
        if not isinstance(text, str):
            return False
        if re.fullmatch(rejection, text.strip(), re.IGNORECASE):
            explicit = True
        elif text.strip().casefold() not in ("", "output format not supported"):
            return False
    return explicit


def check_pbf_page(body):
    """Decode the ID and XY point of every returned FeatureCollectionPBuffer row."""
    oracle = runpy.run_path(str(HERE / "honua-performance/follow-up/mixed-http/oracles.py"))
    fields, varint = oracle["fields"], oracle["varint"]
    try:
        result = dict(fields(dict(fields(body))[2]))[1]
        header = dict(fields(result))
        require(header.get(7, 0) == 0 and not header.get(10) and not header.get(11), "expected XY point PBF")
        names = [dict(fields(v))[1] for k, v in fields(result) if k == 13]
        features = [v for k, v in fields(result) if k == 15]
        require(len(set(names)) == len(names) and b"id" in names and 0 < len(features) <= 100,
                "expected a non-empty PBF page with an ID field")
        seen = set()
        for feature in features:
            parts = list(fields(feature))
            attributes = [dict(fields(v)) for k, v in parts if k == 1]
            require(len(attributes) == len(names), "incomplete attributes")
            object_id = attributes[names.index(b"id")][6]
            require(type(object_id) is int and 0 < object_id < (1 << 63) and object_id not in seen, "invalid ID")
            seen.add(object_id)
            packed = dict(fields(dict(parts)[2]))[3]
            _, pos = varint(packed, 0)
            _, pos = varint(packed, pos)
            require(pos == len(packed), "expected two ordinates")
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ValueError("invalid PBF feature response") from exc


def support_gap(path, jobs, *, benchmarks=None):
    """Support receipts explain a missing comparison. They never count as timings."""
    receipt = unique_json(path.read_bytes(), "support receipt")
    job = jobs[receipt["job"]]
    require(job["id"] == "benchmark-geoservices-pbf", "unverified support gap family")
    scenarios = receipt["scenarios"]
    require(isinstance(scenarios, list) and scenarios and len(set(scenarios)) == len(scenarios)
            and set(scenarios) <= job["scenarios"].keys() and receipt["reason"].strip(), "invalid gap scope or reason")
    responses = receipt["responses"]
    require(responses.keys() == set(SERVERS), "need both support probes")
    failed = []
    inputs = []
    for server, probe in responses.items():
        response = (path.parent / probe["body"]).resolve()
        url = urlparse(probe["url"])
        require(response.is_relative_to(path.parent.resolve()) and response.stat().st_size
                and sha256(response) == probe["sha256"], "missing or modified support probe body")
        require(re.fullmatch("sha256:[0-9a-f]{64}", probe["image_id"]) and url.scheme in ("http", "https")
                and url.hostname, "invalid image or URL in support probe")
        status = probe["status"]
        require(type(status) is int and status in (200, 400, 405, 406, 415, 501), "inconclusive support probe status")
        prefix = "/rest/services/default" if server == "honua" else "/geoserver/gsr/services/geobench"
        require(url.path == f"{prefix}/FeatureServer/0/query", "wrong PBF query endpoint")
        params = parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
        require(params.get("f") == ["pbf"], "PBF probe must explicitly request f=pbf")
        require(params == {"f": ["pbf"], "where": ["1=1"], "outFields": ["*"], "returnGeometry": ["true"],
                           "resultRecordCount": ["100"], "inSR": ["4326"], "outSR": ["4326"],
                           "geometryType": ["esriGeometryEnvelope"], "spatialRel": ["esriSpatialRelIntersects"],
                           "geometry": ["139.5650,35.5650,139.8150,35.8150"]}, "wrong PBF probe window or page")
        inputs.append(probe["image_id"])
        media = probe["content_type"].partition(";")[0].lower().strip()
        body = response.read_bytes()
        if body.lstrip().startswith(b"{"):
            data = unique_json(body, "PBF response")
            require(media in ("", "application/json", "application/geo+json") and rejects_pbf_format(data),
                    "unverified PBF format rejection")
            failed.append(server)
            continue
        require(status == 200 and media in ("application/x-protobuf", "application/protobuf",
                                            "application/vnd.google.protobuf", "application/octet-stream"),
                "unverified PBF response")
        check_pbf_page(body)
    require(len(set(inputs)) == len(SERVERS), "support probes require distinct server images")
    require(len(failed) == 1, "expected one successful and one explicitly unsupported response")
    check_geoservices_deployment(benchmarks, [responses[s]["image_id"] for s in SERVERS], "PBF probe")
    return {"job": job["id"], "scenarios": scenarios,
            "reason": "The server explicitly rejected the PBF output format", "server": failed[0]}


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


def benchmark_snapshot(directory, runtime):
    """Bind patched runs to the frozen files recorded alongside the calibration and measurements."""
    match = re.fullmatch(r"([a-z0-9-]+)-(?:benchmark|calibration)-[48]cpu-[1-5]", directory.name)
    name = match[1] if match else None
    snapshot = PLAN["benchmark"]["harness_snapshots"].get(name)
    if snapshot is None:
        require(runtime["geobench_dirty"] is False, "unrecorded harness changes")
        return None
    require(runtime["geobench_dirty"] is True and runtime["geobench_commit"] == snapshot["base_commit"],
            f"{name} harness base or patch state differs")
    archive = directory.parent / f"{name}-tools.tar.gz"
    require(archive.is_file() and sha256(archive) == snapshot["tools_sha256"],
            f"{name} missing or changed harness snapshot")
    return snapshot["tools_sha256"]


def benchmark_identity(directory, metadata):
    """Identify the deployment without the workload selection, CPU treatment or arm order."""
    runtimes = [load(directory / f"{server}-runtime.json") for server in SERVERS]
    for server, runtime in zip(SERVERS, runtimes, strict=True):
        require(re.fullmatch("[a-f0-9]{40}", runtime["geobench_commit"])
                and re.fullmatch("[a-f0-9]{64}", runtime["dataset_sha256"]),
                f"{server} lacks a harness revision or dataset digest")
        for service, kind in ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6")):
            actual = runtime["services"][service]
            image = metadata["server_images"][kind]
            require(actual["configured_image"] == image and re.fullmatch("sha256:[a-f0-9]{64}", actual["image_id"])
                    and (not image.startswith("sha256:") or actual["image_id"] == image),
                    f"{service} runtime image differs from declared image")
        if server == "geoserver":
            service = runtime["services"][server]
            gsr = (metadata["server_tuning"].get("geoserver", {}).get("gsr_enabled") is True
                   or bool(benchmark_config.GSR_TRACKS.intersection(metadata["tests"])))
            _, jars = plugin_inventory(service.get("jar_sha256"), "gsr" if gsr else "ogc")
            service["jar_sha256"] = list(jars)
            service["logging"] = verified_geoserver_logging(directory, metadata)
    for field in ("geobench_commit", "dataset_sha256", "geobench_dirty"):
        require(runtimes[0][field] == runtimes[1][field], f"unmatched {field}")
    return {
        "generator": {k: v for k, v in metadata["load_generator"].items() if k != "cpus"},
        "tuning": metadata["server_tuning"],
        "services": [r["services"] for r in runtimes],
        "dataset": runtimes[0]["dataset_sha256"],
        "commit": runtimes[0]["geobench_commit"],
        "tools_sha256": benchmark_snapshot(directory, runtimes[0]),
    }


def check_benchmark_deployments(directories, calibrated):
    for directory in directories:
        metadata = load(directory / "benchmark-metadata.json")
        current = benchmark_identity(directory, metadata)
        for track in metadata["tests"]:
            require(current == calibrated.get(track), f"{track} deployment differs from calibration")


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


def verify(index_path, *, replay_workers=1, require_release=False):
    index = unique_json(index_path.read_bytes(), "index")
    require(isinstance(index, dict), "expected an index object")
    root = index_path.parent
    jobs = {j["id"]: j for j in inventory()["jobs"]}
    planned = {f"{j}/{s}" for j, job in jobs.items() for s in job["scenarios"]}
    covered = set()
    issues = []
    gaps = []
    invalid = {"invalid_feature": [], "invalid_raster": []}
    unsupported_cells = set()
    untimed = {}
    invalid_cells = set()
    failed_measurements = {}
    over_budget_benchmarks = {}
    failed_calibrations = []

    def add(job_id):
        cells = job_id if isinstance(job_id, frozenset) else {f"{job_id}/{s}" for s in jobs[job_id]["scenarios"]}
        require(cells and cells <= planned and covered.isdisjoint(cells), f"invalid or duplicate results for {job_id}")
        covered.update(cells)

    def check(label, action):
        try:
            action()
        except (KeyError, ValueError, TypeError, IndexError, OSError, AttributeError, ArithmeticError,
                EOFError, RuntimeError, ImportError, subprocess.SubprocessError, csv.Error, zlib.error) as exc:
            issues.append(f"{label}: {exc}")

    def series():
        measured, withheld, verdicts = benchmark_series(benchmark_dirs, jobs)
        found = measured_support_gaps(benchmark_dirs)
        for job_id, scenarios in {gap["job"]: gap["scenarios"] for gap in found}.items():
            claim({f"{job_id}/{s}" for s in scenarios}, unsupported_cells)
        gaps.extend(found)
        for job_id in measured - {gap["job"] for gap in gaps}:
            add(job_id)
        failed_measurements.update({name: reasons for name, reasons in withheld.items() if name in planned - unsupported_cells})
        over_budget_benchmarks.update(verdicts)
        tile_tiers.update(recorded_tile_tiers(benchmark_dirs))

    tile_tiers = {}
    measured_requests = {}
    raster_measurements = raster_identity.Measurements()

    def raster_results(path, runner):
        requests = {}
        options = {"requests": requests} if runner is raster else {}
        job_id, withheld = runner(path, jobs, measurements=raster_measurements, **options)
        add(job_id)
        measured_requests.update(requests)
        failed_measurements.update(withheld)

    def claim(cells, target):
        require(cells and cells <= planned
                and (covered | invalid_cells | unsupported_cells | untimed.keys()).isdisjoint(cells),
                "invalid or overlapping diagnostic evidence")
        target.update(cells)

    def claim_feature(receipt, source, field):
        """Account for each scenario of a failed preflight under its own verdict."""
        def named(scenarios):
            return {f"{receipt['job']}/{s}" for s in scenarios}

        rest = receipt.get("untimed")
        if receipt["scenarios"] or not rest:
            claim(named(receipt["scenarios"]), invalid_cells)
        for gap in receipt.get("unsupported", []):
            claim(named(gap["scenarios"]), unsupported_cells)
            gaps.append({"job": receipt["job"], **gap, "receipt": source})
        if rest and rest["scenarios"]:
            claim(named(rest["scenarios"]), set())
            untimed.update(dict.fromkeys(named(rest["scenarios"]), rest["reason"]))
        invalid[field].append(receipt)

    def diagnostic(source, field):
        path = root / source
        if field == "invalid_feature":
            claim_feature(invalid_feature(path, jobs, benchmarks=benchmark_dirs), source, field)
            return
        if field == "invalid_raster":
            receipt = invalid_raster(path)
            scenarios = [f"{name}/vu{v}" for name in receipt["failed"] for v in PLAN["raster"]["vus"]]
        else:
            receipt = support_gap(path, jobs, benchmarks=benchmark_dirs)
            scenarios = receipt["scenarios"]
        cells = {f"{receipt['job']}/{s}" for s in scenarios}
        if field == "unsupported":
            claim(cells, unsupported_cells)
            gaps.append({**receipt, "receipt": source})
        else:
            claim(cells, invalid_cells)
            invalid[field].append(receipt)

    def standard_calibrations():
        excluded = {track for track, family in PLAN["benchmark"]["calibration_families"].items()
                    if all(f"benchmark-{member}/{s}" in unsupported_cells for member in family
                           for s in PLAN["benchmark"]["tracks"][member])}
        for row in benchmark_calibration(root, index["benchmark_calibration"], excluded, measurements=benchmark_dirs):
            failed_calibrations.append({"job": f"benchmark-{row['track']}", **row})

    def raster_calibrations(field):
        wms = field == "wms_calibration"
        groups = index[field]
        found = set()
        for group in groups if isinstance(groups, list) else [groups]:
            name, products, failed = raster_calibration(root, group, wms, measurements=raster_measurements)
            cells = {f"{name}/{s}" for s in jobs[name]["scenarios"] if s.rsplit("/", 1)[0] in products}
            require(cells and found.isdisjoint(cells), "empty or duplicated raster calibration")
            found.update(cells)
            failed_calibrations.extend({"job": name, **row} for row in failed)
        prefixes = ("wms-fixed/", "wms-moving/") if wms else ("raster/",)
        expected = {s for s in planned - unsupported_cells - invalid_cells if s.startswith(prefixes)}
        require(found == expected, "missing or unexpected raster calibration rows")

    required = {"benchmark", "feature", "raster", "wms_replay", "benchmark_calibration", "raster_calibration",
                "wms_calibration"}
    optional = {"unsupported", "fatal_feature", "supplemental_calibration", "feature_control", *invalid}
    profile = {}
    if "v2_ogc_work_mem_mib" in index:
        mib = index["v2_ogc_work_mem_mib"]
        require(type(mib) is int and mib == 16, "expected v2_ogc_work_mem_mib of 16")
        require("feature_control" not in index, "tuned OGC cannot reuse legacy controls")
        profile["v2_ogc_work_mem_mib"] = mib
        jobs["feature-ogc-v2"] = {**jobs["feature-ogc-v2"], **profile}
    require(required <= index.keys() <= required | optional | profile.keys() | {"release"}, "invalid or incomplete index keys")
    for field in required | optional:
        require(isinstance(index.get(field, []), (list, dict) if field == "raster_calibration" else list),
                f"malformed {field} index")
    benchmark_dirs = [root / name for name in index["benchmark"]]
    checked_release = {}
    if "release" in index:
        check("release", lambda: checked_release.update(
            release_evidence.verify(root, index, PLAN["raster_source_sha256"], invalid_raster)))
    elif require_release:
        issues.append("release pins required")
    check("benchmark", series)
    for path in index["feature"]:
        check(f"feature {path}", lambda path=path: add(
            feature(root / path, jobs, invalid_measurements=failed_measurements, replay_workers=replay_workers,
                    benchmarks=benchmark_dirs)))
    if profile and not any(name.startswith("feature-ogc-v2/") for name in covered):
        issues.append("tuned work_mem requires the measured complex OGC campaign")
    for name, runner in (("wms_replay", wms_replay), ("raster", raster)):
        for path in index[name]:
            check(f"{name} {path}", lambda path=path, runner=runner: raster_results(root / path, runner))
    def fatal_diagnostics():
        receipt = fatal_feature([root / path for path in index["fatal_feature"]], jobs, benchmarks=benchmark_dirs)
        claim_feature(receipt, index["fatal_feature"], "fatal_feature")

    invalid["fatal_feature"] = []
    if "fatal_feature" in index:
        check("fatal_feature", fatal_diagnostics)

    def repeated_controls():
        import feature_control_review

        original, repeat = (root / name for name in index["feature_control"])
        require(original.resolve() != repeat.resolve(), "calibration repeat must be independent")
        review = feature_control_review.review(original, repeat)
        require(review["original"]["passed"] is False, "expected a failed original calibration")
        if review["repeat"]["passed"]:
            require(repeat.resolve() in {(root / name).resolve() for name in index["feature"]},
                    "passing repeat needs its own measurements")
        else:
            require(review["repeat"]["passed"] is False, "missing calibration decision")
            claim({f"feature-ogc-v2/{s}" for s in jobs["feature-ogc-v2"]["scenarios"]}, invalid_cells)
        invalid["feature_control"] = review

    if "feature_control" in index:
        check("feature_control", repeated_controls)
    for field in sorted(optional - {"fatal_feature", "supplemental_calibration", "feature_control"}):
        for path in index.get(field, []):
            check(f"{field} {path}", lambda path=path, field=field: diagnostic(path, field))
    check("benchmark_calibration", standard_calibrations)
    for field in ("raster_calibration", "wms_calibration"):
        check(field, lambda field=field: raster_calibrations(field))
    supplemental = {"supplemental_qualified_cells": [], "supplemental_withheld_cells": [],
                    "invalid_supplemental_calibrations": []}
    if "supplemental_calibration" in index:
        check("supplemental_calibration", lambda: supplemental.update(supplemental_controls(
            root, index["supplemental_calibration"], jobs, covered, invalid_cells | unsupported_cells,
            failed_measurements, measurements=raster_measurements)))
    # A failed calibration never explains a missing measurement. Only withhold
    # measured cells for the affected family (standard) or product (raster).
    invalid_cells.update(failed_measurements)
    for row in failed_calibrations:
        if row["job"].startswith("benchmark-"):
            family = PLAN["benchmark"]["calibration_families"][row["track"]]
            prefixes = tuple(f"benchmark-{member}/" for member in family)
        else:
            prefixes = (f"{row['job']}/{row['scenario']}/",)
        invalid_cells.update(s for s in covered if s.startswith(prefixes))
    covered.difference_update(invalid_cells)
    unaccounted = planned - covered - unsupported_cells - invalid_cells - untimed.keys()
    return {"complete": covered == planned and not issues, "accounted": not unaccounted and not issues,
            "release": checked_release or None, "release_verified": bool(checked_release) and not unaccounted and not issues,
            "planned": len(planned), "covered": len(covered), "missing": sorted(planned - covered),
            "unaccounted": sorted(unaccounted), "unsupported": gaps, "unsupported_cells": sorted(unsupported_cells),
            "untimed": dict(sorted(untimed.items())), "tile_cache_tiers": tile_tiers,
            **profile, **invalid, "invalid_cells": sorted(invalid_cells), "invalid_measurements": failed_measurements,
            "over_budget_benchmarks": over_budget_benchmarks,
            "shared_raster_requests": shared_raster_requests(measured_requests),
            "invalid_calibrations": failed_calibrations, **supplemental, "issues": issues}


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
