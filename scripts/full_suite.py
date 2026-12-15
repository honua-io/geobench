"""Expand the AWS comparison into runner inputs or verify an archived campaign.

Pass --verify index.json to check an archive. Paths are relative to that file.
"benchmark", "feature" and "wms_replay" list result directories. "raster"
lists manifest files. "raster_calibration" is a {four, eight, result}
mapping to 4-CPU summary, 8-CPU summary and comparison report paths,
or a list of these mappings for disjoint subsets of the raster matrix.
GeoTIFF summaries must retain the adjacent campaign manifest and raw pairs.
"wms_calibration" lists one such mapping per window mode. Each entry in
"benchmark_calibration" follows that layout, with four and eight each
listing three result directories for a disjoint group of tracks.
Optional "unsupported" receipts describe explicit protocol support gaps.
"invalid_feature" optionally lists failed feature preflight directories.
"invalid_raster" lists preflight manifests documenting pixel mismatches.
"fatal_feature" lists two independent v2 GSR smoke runs when a Java
heap failure interrupts preflight. The second run must reproduce the heap
failure or independently prove a page limit violation from its raw body.
These diagnostics count as neither support gaps nor valid timings.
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
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import benchmark_config
import feature_evidence
import k6_results
import paired_features
from feature_contract import (
    ARRIVAL_RATES,
    BUDGET,
    CONCURRENCY,
    CORPORA,
    MODES,
    fingerprint,
    generator_budget,
    request_url,
)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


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
        "GEOBENCH_GENERATOR_HOST": "<generator-host>", "GEOBENCH_SUT_HOST": "<sut-host>",
        "GEOBENCH_GENERATOR_CPUS": str(PLAN["generator_cpus"]),
        "BENCHMARK_MODE": "", "HONUA_NUMBER_MATCHED_POLICY": "Exact",
        "HONUA_GSR_LAYER_ID": "0", "HONUA_STORAGE_PROFILE": "source", "HONUA_WFS_NUMBER_MATCHED_POLICY": "Exact",
        "GEOSERVER_GSR_ENABLED": str(int(gsr)), "AUDIT_SHAPES": "1",
        "STRICT_EQUAL_DB_BUDGET": "1", "STRICT_PAYLOAD_COMPARABLE": "1",
        "CACHE_TIER_DEFAULT": "baseline", "WMTS_CACHE_TIER": "warm_tile_cache",
        "WMTS_CACHE_POLICY": "warm", "RESULT_TIMESTAMP": "<campaign>",
        f"{prefix}_DURATION": f"{spec['measurement']}s", f"{prefix}_WARMUP": f"{spec['warmup']}s",
    }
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
            "--generator-cpus", str(PLAN["generator_cpus"])]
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
    cells = sum(len(j["scenarios"]) for j in jobs)
    return {
        "servers": SERVERS, "repetitions": REPETITIONS, "cells": cells,
        "measurements": sum(len(j["scenarios"]) * j.get("repetitions", REPETITIONS) for j in jobs) * len(SERVERS),
        "jobs": jobs, "benchmark_calibration": PLAN["benchmark"]["calibration"], "calibration_families": families,
        "separate_tracks": {t: {"reason": reason, "scenarios": [s["id"] for s in definitions[t]["scenarios"]]}
                            for t, reason in separate.items()},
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


def feature(directory, jobs):
    """Rebuild the saved feature report against the archived raw point streams."""
    manifest = load(directory / "campaign.json")
    job = jobs[feature_id(manifest["protocol"], manifest["corpus_key"])]
    spec = PLAN["feature"]
    check_fields(manifest, {
        **MODES["comparison"], "mode": "comparison", "servers": SERVERS,
        "corpus_key": job["corpus"], "corpus": load(ROOT / CORPORA[job["corpus"]]),
        "scenarios": list(job["scenarios"]), "honua_profile": spec["honua_profile"],
        "compression": "identity", "number_matched_policy": "Exact", "seed": spec["seed"],
        "honua_compilation": "native-aot", "budget": BUDGET, "generator_budget": generator_budget(PLAN["generator_cpus"]),
        "order": [order(i) for i in range(1, REPETITIONS + 1)],
        "validation_sample_rate": 100, "reuse_fixture": False,
    })
    require(not manifest.get("smoke"), "smoke is not a comparison")
    if job["id"] == "feature-ogc-v2":
        check_v2_ogc_databases(manifest)
    require(manifest["managed_kms"] and manifest["snapshot_sha256"], "missing KMS or harness evidence")
    check_isolation(manifest["isolated_generator"])
    mutable = {"binding", "calibration", "owner", "host", "order", "snapshot_sha256", "fixtures"}
    require(manifest["binding"] == fingerprint({k: v for k, v in manifest.items() if k not in mutable}),
            "feature configuration fingerprint mismatch")
    runpy.run_path(str(HERE / "run-feature-campaign.py"))["verify_snapshot"](directory, manifest)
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
    paired_features.verify_calibrations(directory, manifest)
    paired_features.verify_attempts(directory, load(directory / "report.json"), manifest["order"], manifest["protocol"])
    # The archived JSON contains absolute paths on the original load host.
    for treatment in ("observer_off", "observer_on", "isolated_generator"):
        for i, row in enumerate(manifest["calibration"][treatment]):
            row["raw_points"] = str(directory / "calibration" / f"{treatment}-{i}-{row['sha256']}.jsonl")
    report = feature_evidence.report(directory, manifest, attempts, write=False)
    require(report["publishable"] is True, f"feature evidence failed: {report['publication_failures']}")
    require(report == load(directory / "report.json"), "feature report differs from raw evidence")
    return job["id"]


def check_scenarios(track, entry, rows, scenarios):
    spec = PLAN["benchmark"]
    check_fields(entry, {
        "cache_tier": "warm_tile_cache" if track in spec["warm_tile_cache"] else "baseline",
        "scenario_duration_seconds": float(spec["measurement"]), "warmup_duration_seconds": float(spec["warmup"]),
    })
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
        require(all(math.isfinite(metrics[m]) and metrics[m] > 0 for m in ("rps", "p95"))
                and metrics.get("error_rate_pct", 0) == 0, f"invalid metrics for {track}/{key}")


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
    results, overall = REPORT["collect_results"](directory, metadata)
    require(results.keys() <= set(SERVERS) and {s: results.get(s, {}) for s in SERVERS} == report["results"],
            "results differ from raw k6 evidence")
    require({s: overall.get(s, {}) for s in SERVERS} == report["overall_results"], "overall results differ")
    names = {f"{s}-{track}-run1.json" for s in SERVERS for track in metadata["tests"]}
    require(names == {p.name for p in directory.glob("*-run[0-9]*.json")}, "missing or extra k6 results")
    if raster_failures is None:
        for name in names:
            require(not k6_results.file_failures(directory / name), f"k6 failures in {name}")
    return results


def benchmark(directory, jobs, cpus=None):
    metadata = load(directory / "benchmark-metadata.json")
    check_fields(metadata, {"runs": 1, "audit_shapes": 1})
    require(metadata["servers"] in (SERVERS, SERVERS[::-1]) and metadata["tests"], "invalid servers or tracks")
    tuning = metadata["server_tuning"]
    check_fields(tuning["honua"], {"number_matched_policy": "Exact", "max_concurrent_queries": 6,
                                   "max_connection_pool_size": 6, "adaptive_admission_enabled": False,
                                   "response_caching_enabled": False})
    check_fields(tuning["geoserver"], {"max_connections": 6})
    generator = metadata["load_generator"]
    check_fields(generator, {"mode": "ssh", "cpus": cpus or PLAN["generator_cpus"]})
    check_isolation(generator)
    for kind in ("boot_id", "docker_id"):
        require(generator[f"sut_{kind}"] != generator[f"generator_{kind}"], f"shared {kind}")
    results = check_raw(directory, metadata)
    hashes = {}
    for server in SERVERS:
        require(results[server].keys() == metadata["tests"].keys(), f"{server} track mismatch")
        for track, entry in metadata["tests"].items():
            job = jobs["benchmark-" + track]
            if track in benchmark_config.GSR_TRACKS:
                require(tuning["geoserver"]["gsr_enabled"] is True, "GeoServer GSR plugin disabled")
            check_scenarios(track, entry, results[server][track], job["scenarios"])
            name = f"{server}-{track}-run1.json"
            elapsed = check_schedule(load(directory / name), job["scenarios"])
            digest = sha256(directory / name)
            receipt = load(directory / "generators" / name)
            check_fields(receipt, {**generator, "server": server, "suite": track, "run": 1,
                                   "k6_status": 0, "summary_sha256": digest})
            check_usage(receipt["utilization"], elapsed)
            hashes.setdefault(job["id"], []).append(digest)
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


def raster_errors(raw, requests, metric, tag=""):
    counter = raw[metric + tag]
    numerator, denominator_rest = counter["passes"], counter["fails"]
    require(all(type(v) is int and v >= 0 for v in (numerator, denominator_rest))
            and numerator + denominator_rest == requests > 0
            and k6_results.rate_value(counter) == numerator / requests, f"incomplete raster {metric}{tag}")
    return numerator


TIFF_DIGEST_CHECK = "TIFF matches preflight SHA-256"


def raster_delivery(raw, rows, selected, dimensions, *, digest_checked):
    """Rebuild a complete run, including failures omitted from rankable results."""
    metrics = raw["metrics"]
    requests = metrics["http_reqs"]["count"]
    require(type(requests) is int and requests > 0 and requests == metrics["iterations"]["count"],
            "raster iteration count differs from requests")
    checks = raw["root_group"]["checks"]
    required = {"status is 200", "content-type is tiff", "TIFF has requested dimensions"}
    if digest_checked:
        required.add(TIFF_DIGEST_CHECK)
    require(set(checks) == required, "missing or unexpected raster TIFF checks")
    for check in checks.values():
        require(all(type(check[k]) is int and check[k] >= 0 for k in ("passes", "fails"))
                and check["passes"] + check["fails"] == requests, "incomplete raster checks")
    failures = [c["fails"] for c in checks.values()]
    require(raster_errors(metrics, requests * len(checks), "checks") == requests * len(checks) - sum(failures),
            "raster checks differ from aggregate")
    errors = raster_errors(metrics, requests, "errors")
    http_errors = raster_errors(metrics, requests, "http_req_failed")
    require(max(failures) <= errors <= sum(failures) and http_errors <= errors, "inconsistent raster failures")
    require(sorted(row["scenario"] for row in rows) == sorted(selected), "missing or duplicate raster deliveries")
    require({k for k in metrics if k.startswith("http_reqs{")} == {"http_reqs{bbox_size:" + name + "}"
            for name in selected}, "unexpected raster request tags")
    reasons = []
    if digest_checked and checks[TIFF_DIGEST_CHECK]["fails"]:
        reasons.append(f'{checks[TIFF_DIGEST_CHECK]["fails"]}/{requests} TIFF digest checks failed including warmup')
    for row in rows:
        name, count = row["scenario"], row["requests"]
        tag = "{bbox_size:" + name + "}"
        require(type(count) is int and count > 0 and metrics["http_reqs" + tag]["count"] == count,
                f"missing requests for {name}")
        failed = raster_errors(metrics, count, "errors", tag)
        http = raster_errors(metrics, count, "http_req_failed", tag)
        require(row["errors"] == failed and row["http_failures"] == http <= failed, "invalid delivery error counts")
        size = dimensions[name]
        require(row["delivered_pixels"] == (count - failed) * size["width"] * size["height"]
                and type(row["delivered_body_bytes"]) is int
                and (row["delivered_body_bytes"] > 0 if failed < count else row["delivered_body_bytes"] == 0),
                f"incomplete raster delivery for {name}")
        for metric in ("duration", "waiting", "receiving"):
            value = metrics["http_req_" + metric + tag]["p(95)"]
            require(type(value) in (int, float) and math.isfinite(value) and value >= 0,
                    f"invalid raster {metric} timing for {name}")
        if failed:
            reasons.append(f"{name} {failed}/{count} response checks failed ({http} HTTP failures)")
    warm = requests - sum(r["requests"] for r in rows)
    warm_errors = errors - sum(r["errors"] for r in rows)
    warm_http = http_errors - sum(r["http_failures"] for r in rows)
    require(warm > 0 and 0 <= warm_http <= warm_errors <= warm, "incomplete raster warmup")
    if warm_errors:
        reasons.append(f"warmup {warm_errors}/{warm} response checks failed ({warm_http} HTTP failures)")
    return reasons


def raster_pair(directory, pair, hashes):
    metadata = load(directory / "benchmark-metadata.json")
    require(metadata["servers"] == pair["servers"], "raster server order differs from manifest")
    failures, reasons, deliveries, modes = {}, [], [], set()
    for server in SERVERS:
        shapes = load(directory / f"{server}-response-shapes.json")["entries"]
        for track, settings in metadata["tests"].items():
            file = directory / f"{server}-{track}-run1.json"
            digest = sha256(file)
            require(digest not in hashes, f"reused k6 result: {file}")
            hashes.add(digest)
            raw = load(file)
            selected = settings["selected_scenarios"]
            check_schedule(raw, selected, PLAN["raster"])
            rows = REPORT["raster_delivery_rows"](file, track)
            selected_shapes = [e for e in shapes if e["suite"] == track]
            dimensions = {e["request"]: e["dimensions"] for e in selected_shapes}
            require(len(selected_shapes) == len(selected) and dimensions.keys() == set(selected),
                    "missing, extra or duplicate raster preflight shapes")
            receipt = load(directory / "generators" / file.name)
            checked = "raster_body_sha256" in receipt
            modes.add(checked)
            if checked:
                expected = {e["request"]: e["sha256"] for e in selected_shapes}
                require(all(re.fullmatch("[a-f0-9]{64}", digest) for digest in expected.values())
                        and expected == receipt["raster_body_sha256"], "TIFF checks differ from preflight")
            failed = raster_delivery(raw, rows, selected, dimensions, digest_checked=checked)
            messages = k6_results.file_failures(file)
            require(bool(messages) == bool(failed) and all(m == "missing or failed response checks"
                    or m.startswith(("errors=", "http_req_failed=")) for m in messages),
                    f"unexplained raster failure in {file}: {messages}")
            if failed:
                failures[file.name] = messages
                reasons.extend(f"pair {pair['pair']} {server} {track}/{message}" for message in failed)
            deliveries.extend(rows)
    check_raw(directory, metadata, raster_failures=failures)
    report = load(directory / "report.json")
    require(sorted(deliveries, key=lambda row: row["run"]) == report["raster_delivery"],
            "reported raster delivery differs from k6 counters")
    require(len(modes) == 1, "inconsistent TIFF digest validation within pair")
    return reasons, modes.pop()


def replay_raster(path, cpus, levels):
    spec = PLAN["raster"]
    manifest = load(path)
    scenarios = raster_scenarios(manifest)
    check_fields(manifest, {"scenario_seconds": spec["measurement"], "warmup_seconds": spec["warmup"],
                            "timeout_seconds": spec["timeout"]})
    check_fields(manifest["generator"], {"mode": "ssh", "cpus": cpus})
    check_isolation(manifest["generator"])
    expected = [(rep, vus, order(rep + levels.index(vus)))
                for rep in range(1, REPETITIONS + 1) for vus in (levels if rep % 2 else reversed(levels))]
    require([(p["pair"], p["vus"], p["servers"]) for p in manifest["pairs"]] == expected,
            "raster repetitions or server order mismatch")
    hashes = set()
    failures = {pair["results_dir"]: raster_pair(path.parent / pair["results_dir"], pair, hashes)
                for pair in manifest["pairs"]}
    modes = {mode for _, mode in failures.values()}
    require(len(modes) == 1, "inconsistent TIFF digest validation across pairs")
    checked = modes.pop()
    summary = runpy.run_path(str(HERE / "summarize-raster-pairs.py"))["summarize"](manifest, path.parent)
    cells, withheld = set(), {}
    for group in summary["groups"]:
        check_fields(group, {"profile": spec["profile"], "planned_pairs": REPETITIONS, "issues": []})
        # A failed k6 file invalidates the entire counterbalanced pair in
        # summarize-raster-pairs. Never recover or rank unaffected siblings.
        reasons = []
        for pair in group["pairs"]:
            failed, _ = failures[pair["results_dir"]]
            require(pair["issues"] == (["pair report is invalid"] if failed else []),
                    f"unexplained raster pair issues: {pair['issues']}")
            require(set(pair["scenarios"]) == scenarios, "missing paired raster shapes")
            reasons.extend(failed)
        for name, row in group["scenarios"].items():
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
            if reasons or not checked:
                withheld[cell] = reasons if checked else [*reasons, "missing per-request TIFF digest validation"]
    require(cells == {f"raster/{name}/vu{vus}" for name in scenarios for vus in levels}, "raster scenario mismatch")
    return summary, frozenset(cells), withheld


def raster(path, jobs):
    _, cells, withheld = replay_raster(path, PLAN["generator_cpus"], PLAN["raster"]["vus"])
    require(cells <= {f"raster/{s}" for s in jobs["raster"]["scenarios"]}, "raster scenario mismatch")
    return cells, withheld


def check_wms_attempts(path, blocks, proofs, moving, replay):
    spec = PLAN["wms_replay"]
    expected = replay["order"](spec["repetitions"], products=spec["products"], levels=spec["clients"])
    with gzip.open(path, "rt", newline="") as stream:
        rows = csv.DictReader(stream)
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
                require(all(row[k] == str(v) for k, v in zip(keys, labels)), "misordered WMS attempts")
                for key in ("worker", "request", "start_ns", "end_ns", "total_ns", "bytes", "status"):
                    row[key] = int(row[key])
                expected_requests.remove((row["phase"], row["worker"], row["request"]))
                require(row["end_ns"] - row["start_ns"] == row["total_ns"] > 0
                        and row["bytes"] >= 0 and 0 <= row["status"] <= 599, "invalid WMS attempt")
                if row["error"].strip():
                    continue
                row["headers_ns"] = int(row["headers_ns"])
                require(row["status"] == 200 and row["bytes"] > 0 and 0 < row["headers_ns"] <= row["total_ns"]
                        and re.fullmatch("[0-9a-f]{64}", row["sha256"]), "invalid WMS success")
                if not moving or row["phase"] == "warm":
                    require(row["sha256"] == proofs[product]["arms"][arm]["sha256"], "fixed PNG differs from oracle")
            require(not expected_requests, "missing WMS attempts")
            check_fields(block, replay["block_metrics"](raw))
        require(next(rows, None) is None, "unexpected WMS attempts")


def wms_replay(directory, jobs):
    replay = runpy.run_path(str(HERE / "replay-raster-products.py"))
    spec = PLAN["wms_replay"]
    summary = load(directory / "summary.json")
    require(type(summary["moving"]) is bool, "missing WMS window mode")
    job = jobs["wms-moving" if summary["moving"] else "wms-fixed"]
    check_fields(summary, {"source_sha256": PLAN["raster_source_sha256"], "repetitions": spec["repetitions"],
                           "attempts_per_block": spec["attempts"], "warm_per_client": spec["warm_per_client"],
                           "clients": spec["clients"], "resource_errors": [], "resources_after": summary["resources_before"],
                           "generator": load(directory / "generator.json")})
    settings = {**replay["GS_SETTINGS"], "EXTRA_JAVA_OPTS": "-Xms2g -Xmx2g -XX:+UseG1GC"}
    require(not replay["resource_errors"](summary["resources_before"], geoserver_settings=settings),
            "invalid WMS app or database budget")
    generator = summary["generator"]
    check_fields(generator, {"mode": "ssh", "cpus": PLAN["generator_cpus"]})
    check_isolation(generator)
    require(len(generator["identity"]["affinity"]) == PLAN["generator_cpus"], "WMS generator CPU quota mismatch")
    proofs = load(directory / "oracles.json")
    require(proofs.keys() == set(spec["products"]) | {"edge_control"}, "missing or extra WMS oracle")
    for product, proof in proofs.items():
        for arm in SERVERS:
            require(sha256(directory / f"{product}-{arm}.png") == proof["arms"][arm]["sha256"], "invalid WMS PNG")
    blocks = load(directory / "blocks.json")
    check_wms_attempts(directory / "attempts.csv.gz", blocks, proofs, summary["moving"], replay)
    cells = replay["summarize"](blocks, proofs, [], spec["repetitions"], spec["attempts"],
                                products=spec["products"], levels=spec["clients"])
    require(cells == summary["cells"], "invalid WMS cells")
    return job["id"], {f"{job['id']}/{c['product']}/vu{c['clients']}": c["withheld_reasons"]
                       for c in cells if not c["qualified"]}


def benchmark_series(directories, jobs):
    """Each campaign may split the standard tracks into distinct deployment groups."""
    runs = {}
    seen = set()
    for directory in directories:
        servers, digests = benchmark(directory, jobs)
        for job_id, hashes in digests.items():
            require(len(set(hashes)) == len(SERVERS) and seen.isdisjoint(hashes), f"reused k6 evidence in {job_id}")
            seen.update(hashes)
            runs.setdefault(job_id, []).append(servers)
    for job_id, sequence in runs.items():
        require(sequence == jobs[job_id]["orders"], f"{job_id} repetition count or server order mismatch")
    return set(runs)


def preflight_hashes(directory, attempt, names):
    require(attempt["id"] == f"pair1-{attempt['server']}", "invalid preflight attempt")
    for name in names:
        relative = f"{attempt['id']}/{name}"
        require(sha256(directory / relative) == attempt["artifact_sha256"][relative],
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


def semantic_receipt(directory, attempt, corpus, protocol):
    corpus_key = f"v{corpus['version']}"
    parsed = runpy.run_path(str(HERE / "run-feature-campaign.py"))["preflight_results"]
    specifications = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
    expected_ids = [r["id"] for r in specifications]
    server = attempt["server"]
    names = ["preflight.log", "preflight-input.json", "preflight-preflight.json"]
    if corpus_key == "v2":
        names.append("oracle-values.json")
    path = preflight_hashes(directory, attempt, names)
    checks = parsed((path / "preflight.log").read_text())
    config = load(path / "preflight-input.json")
    check_fields(config, {"protocol": protocol, "limit": corpus["limit"], "compression": "identity",
                          "require_exact_count": protocol == "ogc"})
    requests = config["requests"] + config["preflight_requests"]
    require(checks == load(path / "preflight-preflight.json")
            and [r["id"] for r in checks] == expected_ids == [r["id"] for r in requests],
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
            failed.append({k: row.get(k) for k in ("id", "failure", "expected", "returned")})
        else:
            require(row["failure"] is None and row["returned"] == expected,
                    f"invalid {server} preflight success")
            passed.append(row["id"])
    return failed, passed


def invalid_feature(directory, jobs):
    """Replay both semantic preflight receipts. Report mismatches without inferring unsupported APIs."""
    manifest = load(directory / "campaign.json")
    protocol = manifest["protocol"]
    corpus_key = manifest["corpus_key"]
    job = jobs[feature_id(protocol, corpus_key)]
    corpus = load(ROOT / CORPORA[job["corpus"]])
    check_fields(manifest, {"servers": SERVERS, "corpus_key": job["corpus"], "corpus": corpus,
                            "number_matched_policy": "Exact", "compression": "identity"})
    require(protocol in {"ogc", "gsr"}, "expected a feature query preflight")
    attempts = [a for a in load(directory / "attempts.json") if a["repetition"] == 1]
    require(sorted(a["server"] for a in attempts) == sorted(SERVERS), "missing paired preflight")
    result = {"job": job["id"], "failures": {}, "passed_requests": {}}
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
    require(result["failures"], "no failed feature preflight")
    ids = {row["id"] for rows in result["failures"].values() for row in rows}
    mandatory = "ordering-desc" in ids
    failed_mix = ids.intersection(corpus["mixed"])
    result["mandatory_ordering_failure"] = mandatory
    result["scenarios"] = [s for s in job["scenarios"]
                           if mandatory or s in ids or (failed_mix and s.startswith("mixed:vus:"))]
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
    require(not (path / "preflight-preflight.json").exists(), "use semantic preflight evidence when available")
    runtime = load(path / "runtime.json")["geoserver"]
    check_fields(runtime, {"image": manifest["images"]["geoserver"]["id"], "cpus": 4, "memory": 4 * 1024**3})
    require(re.fullmatch(r"[0-9a-f]{64}", runtime["container"]), "missing fresh GeoServer identity")
    config = load(path / "preflight-input.json")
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
    require(receipt["bytes"] <= 256 * 1024**2, "invalid GSR capture size")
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
    logs = [json.loads(line) for line in (path / "preflight.log").read_text().splitlines() if line.strip()]
    timeout = [entry for entry in logs if entry.get("msg") == "Request Failed"
               and entry.get("error") == f'Get "{first["url"]}": request timeout']
    require(len(timeout) == 1, "missing parcel timeout from k6")
    trace = (path / "geoserver-container.log").read_text()
    require(re.search(r"java\.lang\.OutOfMemoryError: Java heap space\n(?:\s*at [^\n]+\n){0,20}"
                      r"\s*at org\.geoserver\.gsr\.(?:api\.map\.QueryController\.query|translate\.feature\.FeatureEncoder\.feature)\(",
                      trace), "missing GeoServer GSR heap failure")
    return {"container": runtime["container"], "time": timeout[0]["time"], "matched": matched,
            "expected": 100, "request": first["id"], "failure": "java.lang.OutOfMemoryError: Java heap space"}


def fatal_feature(directories, jobs):
    """Retain the scope of a mandatory preflight failure without attributing every request to the crash."""
    require(len(directories) == 2, "need two independent GSR heap failures or one heap failure and an oversized page")
    job = jobs["feature-gsr-v2"]
    corpus = load(ROOT / CORPORA["v2"])
    runs = []
    owners = set()
    inputs = set()
    for i, directory in enumerate(directories):
        manifest = load(directory / "campaign.json")
        check_fields(manifest, {"servers": SERVERS, "corpus_key": "v2", "protocol": "gsr", "mode": "diagnostic",
                                "smoke": True, "compression": "identity", "number_matched_policy": "Exact",
                                "reuse_fixture": False, "repetitions": 1, "honua_compilation": "native-aot",
                                "budget": BUDGET})
        # Only the first attempt predates GeoServer's corrected layer ordinals.
        # The parcel request targets layer 1 in both snapshots.
        expected = json.loads(json.dumps(corpus))
        if i == 0 and manifest["corpus"] != corpus:
            expected["tables"]["bench_roads"]["geoserver_gsr_layer"] = "2"
            expected["tables"]["bench_admin_boundaries"]["geoserver_gsr_layer"] = "3"
        require(manifest["corpus"] == expected and not (directory / "diagnostic-limits.json").exists(),
                "unmatched or capped GSR diagnostic")
        attempts = load(directory / "attempts.json")
        require([a["server"] for a in attempts] == SERVERS, "expected exactly one paired GSR attempt")
        honua, geoserver = attempts
        if i == 1 and manifest.get("capture_gsr_page") is True:
            runs.append(gsr_page_failure(directory, manifest, geoserver, corpus))
        else:
            runs.append(gsr_heap_failure(directory, manifest, geoserver, corpus))
        owners.add(manifest["owner"])
        inputs.add((manifest["images"]["geoserver"]["id"], manifest["dataset_sha256"],
                    geoserver["database_fingerprint"], geoserver["artifact_sha256"]["pair1-geoserver/oracle-values.json"]))
        if i == 1:
            failed, passed = semantic_receipt(directory, honua, corpus, "gsr")
            require(honua["database_fingerprint"] == geoserver["database_fingerprint"]
                    and honua["artifact_sha256"]["pair1-honua/oracle-values.json"]
                    == geoserver["artifact_sha256"]["pair1-geoserver/oracle-values.json"],
                    "different GSR fixture or oracle")
            require([r["id"] for r in failed] == ["buffer-distance"] and "ordering-desc" in passed,
                    "expected a matched Honua preflight with a distance-unit failure")
            check_fields(honua, {"status": "failed", "repetition": 1, "cleaned": True, "rows": {}})
            path = preflight_hashes(directory, honua, ("honua-container.log",))
            exception = "Unsupported distance units: esriSRUnit_DecimalDegree"
            require(failed[0]["failure"] == "missing feature collection"
                    and f"System.ArgumentException: {exception}" in (path / "honua-container.log").read_text(),
                    "missing Honua GSR unsupported distance-unit evidence")
            failed[0]["exception"] = exception
    require(len(owners) == 2 and len({r["container"] for r in runs}) == 2 and len({r["time"] for r in runs}) == 2
            and len(inputs) == 1, "GSR failures must use distinct containers and the same fixture and image")
    return {"job": job["id"], "server": "geoserver", "failures": runs, "scenarios": list(job["scenarios"]),
            "honua_failures": failed, "honua_passed_requests": passed}


def support_gap(path, jobs):
    """Support receipts explain a missing comparison. They never count as timings."""
    receipt = load(path)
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
            data = json.loads(body)
            if "error" in data:
                error = data["error"]
                message = json.dumps(error).lower()
                require(error["code"] in (400, 406, 415, 501) and "pbf" in message
                        and ("not supported" in message or "unsupported" in message), "unverified PBF error")
            else:
                require(status == 200 and media in ("application/json", "application/geo+json")
                        and isinstance(data.get("features"), list), "unverified PBF response mismatch")
            failed.append(server)
            continue
        require(status == 200 and media in ("application/x-protobuf", "application/protobuf",
                                            "application/vnd.google.protobuf", "application/octet-stream"),
                "unverified PBF response")
        fields = runpy.run_path(str(HERE / "honua-performance/follow-up/mixed-http/oracles.py"))["fields"]
        try:
            # ArcGIS FeatureCollectionPBuffer.queryResult.featureResult.
            result = dict(fields(dict(fields(body))[2]))[1]
            names = [dict(fields(v))[1] for k, v in fields(result) if k == 13]
            features = [dict(fields(v)) for k, v in fields(result) if k == 15]
            require(b"id" in names and 0 < len(features) <= 100 and all(r.get(1) and r.get(2) for r in features),
                    "expected a non-empty PBF page with attributes and geometries")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid PBF feature response") from exc
    require(len(set(inputs)) == len(SERVERS), "support probes require distinct server images")
    require(len(failed) == 1, "expected one successful and one explicitly unsupported response")
    return {"job": job["id"], "scenarios": scenarios, "reason": receipt["reason"], "server": failed[0]}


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


def benchmark_calibration(root, groups, excluded=()):
    compare = runpy.run_path(str(HERE / "compare-benchmark-calibration.py"))["compare"]
    expected = {(track, scenario, server) for track, scenarios in PLAN["benchmark"]["calibration"].items()
                for scenario in scenarios for server in SERVERS if track not in excluded}
    covered = set()
    failures = []
    for group in groups:
        four, eight = [[(root / name).resolve() for name in group[k]] for k in ("four", "eight")]
        require(len(four) == len(eight) == 3 and len(set(four + eight)) == 6, "need three distinct calibration pairs")
        report = compare(four, eight)
        require(report == load(root / group["result"]), "benchmark calibration differs from raw evidence")
        def identity(row):
            return row["track"], row["scenario"], row["server"]
        cells = {identity(row) for row in report["rows"]}
        require(cells and covered.isdisjoint(cells), "empty or duplicated calibration group")
        failures.extend(classify_calibration(report, cells, identity))
        covered.update(cells)
    require(covered == expected, "missing or unexpected standard calibration rows")
    return failures


def raster_calibration(root, group, wms=False):
    compare = runpy.run_path(str(HERE / "compare-raster-calibration.py"))["compare"]
    paths = [root / group[k] for k in ("four", "eight")]
    four, eight = map(load, paths)
    result = load(root / group["result"])
    report = compare(four, eight)
    check_fields(result, {**report, "inputs": [sha256(p) for p in paths]})
    if wms:
        spec = PLAN["wms_replay"]
        require(type(four["moving"]) is bool and four["moving"] is eight["moving"], "WMS calibration mode mismatch")
        scenarios = spec["products"]
        vu = max(spec["clients"])
    else:
        spec = PLAN["raster"]
        scenarios = raster_scenarios(four["manifest"])
        vu = max(spec["vus"])
        for path, cpus, submitted in zip(paths, (4, 8), (four, eight), strict=True):
            manifest = path.with_name(submitted["manifest"]["campaign"] + "-manifest.json")
            regenerated, _, withheld = replay_raster(manifest, cpus, [vu])
            require(submitted == regenerated, f"GeoTIFF calibration summary differs from raw evidence: {path}")
            if withheld:
                require(all(row["eligible"] is False for row in report["rows"]),
                        "invalid or unverified TIFF delivery used for calibration")
    expected = {(scenario, vu, server) for scenario in scenarios for server in SERVERS}
    failures = classify_calibration(report, expected, lambda r: (r["scenario"], r["vus"], r["server"]))
    job = ("wms-moving" if four["moving"] else "wms-fixed") if wms else "raster"
    return job, set(scenarios), failures


def verify(index_path):
    index = load(index_path)
    root = index_path.parent
    jobs = {j["id"]: j for j in inventory()["jobs"]}
    planned = {f"{j}/{s}" for j, job in jobs.items() for s in job["scenarios"]}
    covered = set()
    issues = []
    gaps = []
    invalid = {"invalid_feature": [], "invalid_raster": []}
    unsupported_cells = set()
    invalid_cells = set()
    failed_measurements = {}
    failed_calibrations = []

    def add(job_id):
        cells = job_id if isinstance(job_id, frozenset) else {f"{job_id}/{s}" for s in jobs[job_id]["scenarios"]}
        require(cells and cells <= planned and covered.isdisjoint(cells), f"invalid or duplicate results for {job_id}")
        covered.update(cells)

    def check(label, action):
        try:
            action()
        except (KeyError, ValueError, TypeError, IndexError, OSError, AttributeError, ArithmeticError,
                EOFError, RuntimeError, ImportError, subprocess.SubprocessError, csv.Error) as exc:
            issues.append(f"{label}: {exc}")

    def series():
        for job_id in benchmark_series([root / name for name in index["benchmark"]], jobs):
            add(job_id)

    def raster_results(path, runner):
        job_id, withheld = runner(path, jobs)
        add(job_id)
        failed_measurements.update(withheld)

    def claim(cells, target):
        require(cells and cells <= planned and (covered | invalid_cells | unsupported_cells).isdisjoint(cells),
                "invalid or overlapping diagnostic evidence")
        target.update(cells)

    def diagnostic(path, field):
        if field == "invalid_raster":
            receipt = invalid_raster(path)
            scenarios = [f"{name}/vu{v}" for name in receipt["failed"] for v in PLAN["raster"]["vus"]]
        else:
            receipt = invalid_feature(path, jobs) if field == "invalid_feature" else support_gap(path, jobs)
            scenarios = receipt["scenarios"]
        cells = {f"{receipt['job']}/{s}" for s in scenarios}
        if field == "unsupported":
            claim(cells, unsupported_cells)
            gaps.append(receipt)
        else:
            claim(cells, invalid_cells)
            invalid[field].append(receipt)

    def standard_calibrations():
        excluded = {track for track, family in PLAN["benchmark"]["calibration_families"].items()
                    if all(f"benchmark-{member}/{s}" in unsupported_cells for member in family
                           for s in PLAN["benchmark"]["tracks"][member])}
        for row in benchmark_calibration(root, index["benchmark_calibration"], excluded):
            failed_calibrations.append({"job": f"benchmark-{row['track']}", **row})

    def raster_calibrations(field):
        wms = field == "wms_calibration"
        groups = index[field]
        found = set()
        for group in groups if isinstance(groups, list) else [groups]:
            name, products, failed = raster_calibration(root, group, wms)
            cells = {f"{name}/{s}" for s in jobs[name]["scenarios"] if s.rsplit("/", 1)[0] in products}
            require(cells and found.isdisjoint(cells), "empty or duplicated raster calibration")
            found.update(cells)
            failed_calibrations.extend({"job": name, **row} for row in failed)
        prefixes = ("wms-fixed/", "wms-moving/") if wms else ("raster/",)
        expected = {s for s in planned - unsupported_cells - invalid_cells if s.startswith(prefixes)}
        require(found == expected, "missing or unexpected raster calibration rows")

    required = {"benchmark", "feature", "raster", "wms_replay", "benchmark_calibration", "raster_calibration",
                "wms_calibration"}
    optional = {"unsupported", "fatal_feature", *invalid}
    require(required <= index.keys() <= required | optional, "invalid or incomplete index keys")
    for field in required | optional:
        require(isinstance(index.get(field, []), (list, dict) if field == "raster_calibration" else list),
                f"malformed {field} index")
    check("benchmark", series)
    for path in index["feature"]:
        check(f"feature {path}", lambda path=path: add(feature(root / path, jobs)))
    for name, runner in (("wms_replay", wms_replay), ("raster", raster)):
        for path in index[name]:
            check(f"{name} {path}", lambda path=path, runner=runner: raster_results(root / path, runner))
    def fatal_diagnostics():
        receipt = fatal_feature([root / path for path in index["fatal_feature"]], jobs)
        claim({f"{receipt['job']}/{s}" for s in receipt["scenarios"]}, invalid_cells)
        invalid["fatal_feature"].append(receipt)

    invalid["fatal_feature"] = []
    if "fatal_feature" in index:
        check("fatal_feature", fatal_diagnostics)
    for field in sorted(optional - {"fatal_feature"}):
        for path in index.get(field, []):
            check(f"{field} {path}", lambda path=path, field=field: diagnostic(root / path, field))
    check("benchmark_calibration", standard_calibrations)
    for field in ("raster_calibration", "wms_calibration"):
        check(field, lambda field=field: raster_calibrations(field))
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
    unaccounted = planned - covered - unsupported_cells - invalid_cells
    return {"complete": covered == planned and not issues, "accounted": not unaccounted and not issues,
            "planned": len(planned), "covered": len(covered), "missing": sorted(planned - covered),
            "unaccounted": sorted(unaccounted), "unsupported": gaps, "unsupported_cells": sorted(unsupported_cells),
            **invalid, "invalid_cells": sorted(invalid_cells), "invalid_measurements": failed_measurements,
            "invalid_calibrations": failed_calibrations, "issues": issues}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", type=Path, metavar="INDEX")
    args = parser.parse_args(argv)
    if not args.verify:
        print(json.dumps(inventory(), indent=2))
        return 0
    try:
        result = verify(args.verify)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        result = {"complete": False, "accounted": False, "issues": [f"invalid index: {exc}"]}
    print(json.dumps(result, indent=2))
    return int(not result["complete"])


if __name__ == "__main__":
    raise SystemExit(main())
