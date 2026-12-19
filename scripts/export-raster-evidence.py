#!/usr/bin/env python3
"""Publish a field-limited JSON extract from a paired raster summary."""

import argparse
import json
import math
import re
from pathlib import Path

from evidence_json import unique_json
from geoserver_logging import require_geoserver_logging
from raster_db_io import LOCAL_WINDOW, REMOTE_WINDOW
from raster_window import COUNTS, DRAIN_COUNTS, window_counts

SERVERS = ("honua", "geoserver")
TRACKS = ("wcs", "cog-export")
SCENARIOS = ("small", "medium", "large", "hd512", "native256", "source16", "source384")
METRICS = ("p95", "waiting_p95_ms", "receiving_p95_ms", "rps")
DB_COUNTS = ("blocks_hit", "blocks_read", "temp_files", "temp_bytes")
RELATION_COUNTS = ("heap_read", "heap_hit", "index_read", "index_hit", "toast_read", "toast_hit",
                   "toast_index_read", "toast_index_hit")
DISTRIBUTION = ("blocks", "min", "median", "max")


def numbers(data, keys):
    return {k: data[k] for k in keys if type(data.get(k)) in (int, float) and math.isfinite(data[k])}


def digest(data, key):
    value = data.get(key)
    if isinstance(value, str) and re.fullmatch(r"(?:sha256:)?(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        return {key: value}
    return {}


def scenario_name(name):
    track, _, scenario = name.partition("/")
    if track not in TRACKS or scenario not in SCENARIOS:
        raise ValueError("unknown raster track/scenario in summary")
    return name


def configuration(pair):
    config = {"provenance": {}, "workload": {}, "server_tuning": {}}
    for server, data in pair["provenance"].items():
        if server not in SERVERS:
            continue
        services = {}
        for role in ("server", "database", "driver"):
            service = data["services"][role]
            services[role] = {**digest(service, "image_id"), **digest(service, "revision"),
                              **numbers(service, ("cpus", "memory_bytes"))}
            if role == "driver" and service.get("mode") == "ssh":
                services[role].update(mode="ssh", **numbers(service, ("generator_engine_cpus",)))
            if server == "geoserver" and role == "server" and "glibc_allocator" in service:
                services[role]["glibc_allocator"] = numbers(service["glibc_allocator"], ("MALLOC_ARENA_MAX", "MALLOC_TRIM_THRESHOLD_"))
            if server == "geoserver" and role == "server" and "logging" in service:
                services[role]["logging"] = service["logging"]
            # A configured tag identifies custom server builds with no source-revision label.
            # Keep only its portable tag component. Registries and repository names stay local.
            tag = re.fullmatch(r"[^:@]+:([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})",
                               service.get("configured_image", "").rsplit("/", 1)[-1])
            if tag:
                services[role]["configured_tag"] = tag.group(1)
        config["provenance"][server] = {**digest(data, "geobench_commit"), **digest(data, "dataset_sha256"),
                                        **digest(data, "raster_source_sha256"), "services": services,
                                        "geobench_dirty": data.get("geobench_dirty") if type(data.get("geobench_dirty")) is bool else None}
        tuning = pair["server_tuning"].get(server, {})
        selected = numbers(tuning, ("max_concurrent_queries", "max_connection_pool_size", "min_connection_pool_size",
                                    "max_connections", "min_connections"))
        for key in ("adaptive_admission_enabled", "response_caching_enabled", "prepared_statements"):
            if type(tuning.get(key)) is bool:
                selected[key] = tuning[key]
        if server == "geoserver":
            # Only publish recognized resource flags. Free-form options may contain local paths or secrets.
            options = tuning.get("extra_java_opts", "").split()
            flags = [flag for flag in options if re.fullmatch(
                r"(?:-Xm[sx]|-XX:MaxDirectMemorySize=)[0-9]+[kKmMgG]?|-XX:\+Use(?:G1|Serial|Parallel|Z|Shenandoah)GC", flag)]
            if flags:
                selected["configured_jvm_resource_flags"] = flags
        config["server_tuning"][server] = selected
    for track in TRACKS:
        if track not in pair["workload"]:
            continue
        data = pair["workload"][track]
        workload = numbers(data, ("vus", "scenario_duration_seconds", "warmup_duration_seconds", "timeout_seconds"))
        if data.get("separate_drain") is True:
            workload["separate_drain"] = True
        workload["window_mode"] = data.get("window_mode", "moving")
        if workload["window_mode"] not in ("aligned", "moving"):
            raise ValueError("unknown window mode")
        if data.get("cache_tier") is not None:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", data["cache_tier"]):
                raise ValueError("cache tier must be a portable identifier")
            workload["cache_tier"] = data["cache_tier"]
        if "postgis_log_min_duration_statement" in data:
            threshold = str(data["postgis_log_min_duration_statement"])
            if re.fullmatch(r"(?:-1|[0-9]+(?:ms|s|min)?)", threshold):
                workload["postgis_log_min_duration_statement"] = threshold
        workload["selected_scenarios"] = [s for s in data["selected_scenarios"] if s in SCENARIOS]
        if workload["selected_scenarios"] != data["selected_scenarios"]:
            raise ValueError("unknown selected raster scenario")
        config["workload"][track] = workload
    return config


def database_receipt(data):
    if data["status"] != "available":
        return {"status": "unavailable"}
    if data.get("window") not in (LOCAL_WINDOW, REMOTE_WINDOW):
        raise ValueError("unknown database measurement window")
    receipt = {"status": "available", "window": data["window"], **numbers(data, ("block_size",)),
               "database": numbers(data["database"], DB_COUNTS)}
    if isinstance(data.get("changed_tables"), dict):
        receipt["changed_tables"] = {}
        for name, counters in data["changed_tables"].items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("unsupported database relation identifier")
            receipt["changed_tables"][name] = numbers(counters, RELATION_COUNTS)
        if all(len(counters) == len(RELATION_COUNTS) for counters in receipt["changed_tables"].values()):
            receipt["absent_relation_counters_are_zero"] = True
            receipt["changed_tables"] = {name: {k: v for k, v in counters.items() if v}
                                         for name, counters in receipt["changed_tables"].items()}
    else:
        receipt["relation_counters_available"] = False
    return receipt


def pair_record(pair):
    order = pair.get("observed_server_order")
    record = {**numbers(pair, ("pair",)), **digest(pair, "configuration_sha256"),
              "issue_count": len(pair["issues"]), "fairness_passed": pair.get("fairness", {}).get("passed") is True,
              "scenarios": {}, "database_io": {}}
    if isinstance(order, list) and sorted(order) == sorted(SERVERS):
        record["observed_server_order"] = order
    if pair.get("server_state"):
        record["server_state"] = {}
        for server in SERVERS:
            state = pair["server_state"].get(server, {})
            if not state:
                continue
            selected = numbers(state, ("exit_code", "restart_count"))
            if type(state.get("oom_killed")) is bool:
                selected["oom_killed"] = state["oom_killed"]
            if state.get("status") in ("created", "running", "paused", "restarting", "removing", "exited", "dead"):
                selected["status"] = state["status"]
            record["server_state"][server] = selected
    for name, source in pair["scenarios"].items():
        track, _ = scenario_name(name).split("/")
        workload = pair["workload"][track]
        duration = workload["scenario_duration_seconds"]
        row = {"issue_count": len(source["issues"]), **digest(source, "product_sha256"), "arms": {}}
        if source.get("audit_scope") in ("fixed timed window", "off-load sample"):
            row["audit_scope"] = source["audit_scope"]
        verdict = source.get("shape", {}).get("verdict")
        row["shape_verdict"] = verdict if verdict in ("Comparable", "Not comparable", "Partial") else "Unavailable"
        for server in SERVERS:
            arm = source["arms"][server]
            metrics = numbers(arm["metrics"], METRICS)
            counts = numbers(arm["delivery"], COUNTS + DRAIN_COUNTS)
            window = window_counts(counts, separate_drain=workload.get("separate_drain", False), vus=workload["vus"])
            if "requests" in window and (duration <= 0 or metrics.get("rps") != window["requests"] / duration):
                raise ValueError("regenerate the paired summary using exact completion rates")
            attempts, errors = window.get("requests"), window.get("errors")
            if type(attempts) is int and type(errors) is int and 0 <= errors <= attempts:
                metrics["checked_rasters_per_second"] = (attempts - errors) / duration
            if duration > 0 and "delivered_body_bytes" in window and "delivered_pixels" in window:
                metrics["body_bytes_per_second"] = window["delivered_body_bytes"] / duration
                metrics["output_mpix_per_second"] = window["delivered_pixels"] / duration / 1_000_000
            row["arms"][server] = {**metrics, **counts, "issue_count": len(arm["issues"])}
            if "attempt_timing_ms" in arm:
                row["arms"][server]["attempt_timing_ms"] = numbers(
                    arm["attempt_timing_ms"], ("duration_p95", "waiting_p95", "receiving_p95"))
        record["scenarios"][name] = row
    for track in TRACKS:
        for server, resources in pair.get("sampled_containers", {}).get(track, {}).items():
            if server in SERVERS:
                fields = ("samples", "first_offset_seconds", "last_offset_seconds", "sampled_peak_memory_bytes",
                          "sampled_block_read_bytes", "sampled_block_write_bytes")
                record.setdefault("sampled_containers", {}).setdefault(track, {})[server] = {
                    **numbers(resources, ("window_seconds",)),
                    **{role: numbers(resources[role], fields) for role in ("server", "database") if role in resources}}
        if track in pair["database_io"]:
            record["database_io"][track] = {s: database_receipt(pair["database_io"][track][s]) for s in SERVERS}
    return record


def export(summary):
    output = {"schema_version": 1, "configurations": {}, "groups": [],
              "scope": "Per-pair p95, waiting (TTFB) p95 and receiving p95 are milliseconds. Rps counts "
                       "completed HTTP attempts. For rejected runs, attempt_timing_ms includes failed requests and is diagnostic only. "
                       "Checked rasters/s counts responses passing the timed HTTP and format checks. "
                       "All rates use configured scenario seconds. With separate_drain, rates exclude responses "
                       "completed at or after the cutoff. Totals, latency and validation include them. "
                       "Legacy rates include drained completions. Ratios are paired "
                       "Honua/GeoServer. Database counters span one suite, including the isolated route probe when enabled, warmup and drain. They "
                       "exclude reader filesystem I/O. An empty changed_tables object means zero relation deltas. "
                       "Docker samples report peak observed memory and changes in rounded container device counters "
                       "between the first and last samples. Time offsets are relative to the suite I/O snapshot. "
                       "Device counters include unrelated activity in the container and exclude page-cache hits."}
    manifest = summary["manifest"]
    output.update(digest(manifest, "source_sha256"))
    if re.fullmatch(r"[a-z0-9][a-z0-9-]*", manifest.get("campaign") or ""):
        output["campaign"] = manifest["campaign"]
    for group in summary["groups"]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", group["profile"]):
            raise ValueError("profile must be a portable identifier")
        public = {"profile": group["profile"], **numbers(group, ("vus", "planned_pairs")),
                  "issue_count": len(group["issues"]), "pairs": [], "scenarios": {}}
        ratios = any("honua_over_geoserver" in row and "withheld" not in row for row in group["scenarios"].values())
        if ratios and not group["pairs"]:
            raise ValueError("paired ratios require GeoServer logging evidence")
        for pair in group["pairs"]:
            record = pair_record(pair)
            identity = record.get("configuration_sha256")
            # Check every arm, including repeats of an already exported configuration.
            service = pair.get("provenance", {}).get("geoserver", {}).get("services", {}).get("server", {})
            if ratios and not (identity and record["fairness_passed"]):
                raise ValueError("paired ratios require a verified configuration and logging audit")
            if (identity and record["fairness_passed"]) or "logging" in service:
                opts = pair["server_tuning"].get("geoserver", {}).get("extra_java_opts", "")
                require_geoserver_logging(service.get("logging"), extra_java_opts=opts)
            if identity and identity not in output["configurations"]:
                output["configurations"][identity] = configuration(pair)
            public["pairs"].append(record)
        for name, source in group["scenarios"].items():
            row = numbers(source, ("eligible_pairs", "planned_pairs"))
            row["arms"] = {s: {k: numbers(a[k], DISTRIBUTION) for k in METRICS + DRAIN_COUNTS if k in a}
                           for s, a in source["arms"].items() if s in SERVERS}
            if "honua_over_geoserver" in source and "withheld" not in source:
                row["honua_over_geoserver"] = {k: numbers(source["honua_over_geoserver"][k], DISTRIBUTION)
                                               for k in ("p95", "rps")}
            else:
                row["withheld"] = True
                if source.get("withheld") in ("one or more planned pairs is missing, invalid or lacks comparable products",
                                              "pair configurations or audited products changed across blocks"):
                    row["withheld_reason"] = source["withheld"]
            public["scenarios"][scenario_name(name)] = row
        output["groups"].append(public)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        public = export(unique_json(args.summary.read_text(), args.summary.name))
        args.output.write_text(json.dumps(public, indent=2, allow_nan=False) + "\n")
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
