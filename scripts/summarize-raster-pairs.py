#!/usr/bin/env python3
"""Summarize the JSON manifest written by run-raster-campaign.py and its per-pair reports.

Result paths are relative to the manifest. Each pressure level and named profile
has its own block distributions. An incomplete group still reports observations
and identifies why paired ratios are withheld.
"""

import argparse
import hashlib
import json
import math
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from evidence_json import unique_json
from geoserver_logging import verified_geoserver_logging
from geoserver_runtime import release_inventory
from raster_container_stats import sampled_resources
from raster_source_evidence import audited_shape_entries, compare_raster_evidence
from raster_window import COUNTS, DRAIN_COUNTS, window_counts

SERVERS = ("honua", "geoserver")
TRACKS = ("wcs", "cog-export")
METRICS = ("p50", "p95", "p99", "rps", "waiting_p95_ms", "receiving_p95_ms",
           "body_bytes_per_request", "body_bytes_per_second", "output_pixels_per_request", "output_mpix_per_second")
IO_COUNTS = ("blocks_read", "blocks_hit", "temp_files", "temp_bytes")


def read_object(path):
    value = unique_json(path.read_text(encoding="utf-8"), path.name)
    if not isinstance(value, dict):
        raise TypeError(f"{path.name} must contain a JSON object")
    return value


def positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def distribution(values):
    return {"blocks": len(values), "min": min(values), "median": statistics.median(values), "max": max(values)}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def fairness(directory):
    command = [sys.executable, str(Path(__file__).with_name("audit-fairness.py")), "--results-dir", str(directory),
               "--servers", ",".join(SERVERS), "--min-runs", "1", "--strict-equal-db-budget"]
    # Evaluate strict payload equivalence separately per scenario. A failed sibling
    # scenario must have an explicit disposition without erasing the other arms.
    proc = subprocess.run(command, capture_output=True, text=True, check=False)
    return {"passed": proc.returncode == 0, "findings": (proc.stdout or proc.stderr).strip().splitlines()}


def isolated_driver(directory, server, tracks, config):
    driver = None
    for track in tracks:
        receipt = read_object(directory / "generators" / f"{server}-{track}-run1.json")
        if any(receipt.get(key) != config.get(key) for key in
               ("mode", "generator_host", "sut_host", "k6_image", "cpus", "memory_bytes")):
            raise ValueError(f"{server}/{track} generator differs from manifest")
        endpoint = str(receipt.get("endpoint", ""))
        sut = re.escape(config["sut_host"])
        if not re.fullmatch(rf"http://{sut}:[0-9]+", endpoint) or not 0 < int(endpoint.rsplit(":", 1)[1]) <= 65535:
            raise ValueError(f"{server}/{track} generator endpoint differs from manifest")
        if receipt.get("route_probe") != {"passed": True, "verified_requests": 1, "server": server, "suite": track}:
            raise ValueError(f"{server}/{track} lacks a passing route probe")
        topology = [receipt.get(f"{host}_{key}") for key in ("boot_id", "docker_id") for host in ("sut", "generator")]
        if not all(topology) or topology[0] == topology[1] or topology[2] == topology[3]:
            raise ValueError(f"{server}/{track} generator shares its host or Docker engine with the SUT")
        if not (type(receipt.get("generator_engine_cpus")) is int and type(config.get("cpus")) is int
                and 0 < config["cpus"] <= receipt["generator_engine_cpus"] and positive(config["memory_bytes"])
                and re.fullmatch(r".+@sha256:[a-f0-9]{64}", config["k6_image"])
                and re.fullmatch(r"sha256:[a-f0-9]{64}", receipt.get("image_id") or "")):
            raise ValueError(f"{server}/{track} is missing generator image or CPU capacity evidence")
        current = {"mode": "ssh", "configured_image": config["k6_image"], "image_id": receipt["image_id"],
                   "cpus": config["cpus"], "memory_bytes": config["memory_bytes"],
                   "generator_engine_cpus": receipt["generator_engine_cpus"], "topology_sha256": fingerprint(topology)}
        if driver is not None and current != driver:
            raise ValueError(f"{server} generator changed between workloads")
        driver = current
    return driver


def provenance(directory, server, driver=None):
    runtime = read_object(directory / f"{server}-runtime.json")
    services = {}
    for role, name in (("server", server), ("database", f"postgis-{server}"), ("driver", "k6")):
        if role == "driver" and driver is not None:
            services[role] = driver
            continue
        service = runtime["services"][name]
        if not (re.fullmatch(r"sha256:[a-f0-9]{64}", service.get("image_id") or "")
                and positive(service.get("cpus")) and positive(service.get("memory_bytes"))):
            raise ValueError(f"{name} is missing an image ID or resource limits")
        services[role] = {key: service[key] for key in ("configured_image", "image_id", "cpus", "memory_bytes")}
        if name == "geoserver":
            if "glibc_allocator" in service:
                services[role]["glibc_allocator"] = service["glibc_allocator"]
            jars = release_inventory(service.get("jar_sha256"), service["configured_image"])
            if jars is not None:
                services[role]["jar_sha256"] = jars
        revision = (service.get("oci_labels") or {}).get("org.opencontainers.image.revision")
        if revision:
            services[role]["revision"] = revision
    details = {key: runtime[key] for key in ("geobench_commit", "geobench_dirty", "dataset_sha256")}
    if not (re.fullmatch("[a-f0-9]{40}", details["geobench_commit"] or "")
            and re.fullmatch("[a-f0-9]{64}", details["dataset_sha256"] or "")):
        raise ValueError(f"{server} is missing dataset or harness provenance")
    return {**details, "services": services}


def io_receipt(directory, server, track):
    path = Path("diagnostics") / server / f"{track}-run1-io.json"
    try:
        data = read_object(directory / path)
        summary = data["summary"]
        if summary["status"] != "available":
            return {"path": str(path), "window": data.get("window"), **summary}
        counters = {key: summary["database"][key] for key in IO_COUNTS}
        if not data["window"] or not positive(summary["block_size"]) or any(
            type(value) is not int or value < 0 for value in counters.values()
        ):
            raise ValueError("invalid database counters or window")
        receipt = {"path": str(path), "window": data["window"], "status": "available", "database": counters,
                   "block_size": summary["block_size"], "from": summary.get("from"), "to": summary.get("to")}
        # Whole-database activity also includes background work. Retain the
        # measured relation deltas so a reader can identify raster heap/TOAST I/O.
        if isinstance(summary.get("changed_tables"), dict):
            receipt["changed_tables"] = summary["changed_tables"]
        else:
            receipt["tables_unavailable"] = summary.get("tables_unavailable", "no relation-level evidence")
        return receipt
    except (KeyError, OSError, TypeError, ValueError) as exc:
        return {"path": str(path), "status": "unavailable", "reason": str(exc)}


def collect_scenario(report, shapes, track, scenario, window_mode, duration_seconds, *, separate_drain=False, vus=None):
    fixed_window = scenario == "native256" or window_mode == "aligned"
    block = {"issues": [], "arms": {}, "audit_scope": "fixed timed window" if fixed_window else "off-load sample"}
    if not fixed_window:
        block["issues"].append("The off-load sample does not verify the moving windows used under load")
    samples = []
    for server in SERVERS:
        issues = []
        entries = [e for e in shapes[server] if e.get("suite") == track and e.get("request") == scenario]
        deliveries = [d for d in report.get("raster_delivery", []) if d.get("scenario") == scenario
                      and d.get("run") == f"{server}-{track}-run1.json"]
        metrics = report.get("results", {}).get(server, {}).get(track, {}).get(scenario, {})
        counts = {key: deliveries[0].get(key) for key in COUNTS} if len(deliveries) == 1 else {}
        if len(deliveries) == 1:
            counts.update({key: deliveries[0][key] for key in DRAIN_COUNTS if key in deliveries[0]})
        window = window_counts(counts, separate_drain=separate_drain, vus=vus)
        measured = {key: metrics[key] for key in ("p50", "p95", "p99", "waiting_p95_ms", "receiving_p95_ms")
                    if type(metrics.get(key)) in (int, float) and math.isfinite(metrics[key]) and metrics[key] >= 0}
        if type(window.get("requests")) is int:
            measured["rps"] = window["requests"] / duration_seconds
            # The display report rounds these rates. Derive the paired values from
            # exact counters so a small output can still register below 0.001 Mpix/s.
            for total, mean, rate, unit in (
                ("delivered_body_bytes", "body_bytes_per_request", "body_bytes_per_second", 1),
                ("delivered_pixels", "output_pixels_per_request", "output_mpix_per_second", 1_000_000),
            ):
                if type(window.get(total)) is int and window[total] >= 0:
                    measured[rate] = window[total] / duration_seconds / unit
                    if window["requests"] > 0:
                        measured[mean] = window[total] / window["requests"]
        block["arms"][server] = {"metrics": measured, "delivery": counts, "issues": issues}
        if len(entries) != 1 or entries[0].get("status") != 200:
            issues.append("lacks exactly one HTTP 200 shape audit")
        else:
            samples.append(entries[0])
            if scenario != "native256" and window_mode == "aligned" and entries[0].get("window_mode") != "aligned":
                block["issues"].append(f"{server}: shape audit lacks the aligned timed window")
        if not all(positive(measured.get(key)) for key in ("p95", "rps")) or metrics.get("error_rate_pct") != 0:
            issues.append("incomplete or failing measured HTTP metrics")
        for key in ("waiting_p95_ms", "receiving_p95_ms"):
            if key not in measured:
                issues.append(f"missing or invalid {key}")
        if any(type(counts.get(key)) is not int or counts[key] < 0 for key in COUNTS):
            issues.append("incomplete exact delivery counters")
        elif counts["errors"] or counts["http_failures"] or not counts["requests"] or not counts["delivered_body_bytes"]:
            issues.append("empty delivery or request failures")
        elif len(entries) == 1:
            size = entries[0].get("dimensions") or {}
            if counts["delivered_pixels"] != counts["requests"] * size.get("width", 0) * size.get("height", 0):
                issues.append("delivered pixels differ from requests × audited dimensions")
        block["issues"].extend(f"{server}: {issue}" for issue in issues)
    if len(samples) == 2:
        verdict, note = compare_raster_evidence(samples)
        block["shape"] = {"verdict": verdict, "reason": note}
        if verdict != "Comparable":
            block["issues"].append(note)
        else:
            block["product_sha256"] = fingerprint({key: samples[0][key] for key in
                                                  ("source_sha256", "dimensions", "image_format", "decoded_pixels")})
    return block


def add_attempt_timings(pair, directory, track, selected):
    """Preserve failed-run timing for diagnosis without feeding rankable metrics."""
    for server in SERVERS:
        arms = {name: pair["scenarios"][f"{track}/{name}"]["arms"][server] for name in selected}
        missing = {name: arm for name, arm in arms.items()
                   if "p95" not in arm["metrics"] and positive(arm["delivery"].get("requests"))}
        if not missing:
            continue
        try:
            raw = read_object(directory / f"{server}-{track}-run1.json").get("metrics")
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(raw, dict):
            continue
        for name, arm in missing.items():
            tag = "{bbox_size:" + name + "}"
            requests = raw.get("http_reqs" + tag)
            if not isinstance(requests, dict) or requests.get("count") != arm["delivery"]["requests"]:
                continue
            timings = {}
            for metric in ("duration", "waiting", "receiving"):
                trend = raw.get("http_req_" + metric + tag)
                value = trend.get("p(95)") if isinstance(trend, dict) else None
                if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                    timings[metric + "_p95"] = value
            if timings:
                arm["attempt_timing_ms"] = timings


def read_pair(directory, plan, manifest):
    pair = {**plan, "issues": [], "scenarios": {}, "database_io": {}}
    try:
        # Older runs have no snapshot. A captured failure invalidates the pair
        # even when k6 happened to finish before the server died.
        pair["server_state"] = {}
        for server in SERVERS:
            path = directory / "diagnostics" / server / "server-state.json"
            if path.is_file():
                state = read_object(path)
                pair["server_state"][server] = state
                if (state.get("status") != "running" or state.get("oom_killed") is not False
                        or state.get("exit_code") != 0 or state.get("restart_count") != 0):
                    pair["issues"].append(f"{server} failed its end-of-run container state check")
        meta = read_object(directory / "benchmark-metadata.json")
        tests = {t: meta["tests"][t] for t in TRACKS if t in meta["tests"]}
        report = read_object(directory / "report.json")
        if meta.get("runs") != 1 or report.get("runs") != 1:
            pair["issues"].append("each pair needs one fresh run per server")
        if not tests or sorted(meta["servers"]) != sorted(SERVERS) or report["run_metadata"]["tests"] != meta["tests"]:
            pair["issues"].append("unexpected server selection or inconsistent test metadata")
        pair["observed_server_order"] = meta["servers"]
        if "servers" in plan and plan["servers"] != meta["servers"]:
            pair["issues"].append("observed server order differs from manifest")
        planned = manifest.get("scenarios")
        if planned is not None and set(planned) != set(tests):
            pair["issues"].append("observed tracks differ from manifest")
        tuning = meta["server_tuning"]
        if not positive(tuning["honua"]["max_concurrent_queries"]) or (
            tuning["honua"]["max_concurrent_queries"] != tuning["geoserver"]["max_connections"]
        ):
            pair["issues"].append("missing or unequal database admission budgets")
        if plan["profile"] == "baseline" and (
            tuning["honua"].get("adaptive_admission_enabled") is not False
            or tuning["honua"].get("response_caching_enabled") is not False
            or any(settings.get("cache_tier") != "baseline" for settings in tests.values())
        ):
            pair["issues"].append("baseline requires fixed admission and documented baseline caches")
        pair["fairness"] = fairness(directory)
        if not pair["fairness"]["passed"]:
            pair["issues"].append("strict fairness audit failed")
        generator = manifest.get("generator")
        remote = (meta.get("load_generator") or {}).get("mode") == "ssh"
        if (generator is not None) != remote or (remote and generator.get("mode") != "ssh"):
            raise ValueError("load generator mode differs between the campaign and pair metadata")
        drivers = {s: isolated_driver(directory, s, tests, generator) for s in SERVERS} if remote else {}
        if remote and drivers["honua"] != drivers["geoserver"]:
            raise ValueError("different isolated generators or quotas were used between servers")
        pair["provenance"] = pins = {s: provenance(directory, s, drivers.get(s)) for s in SERVERS}
        h, g = (pins[s] for s in SERVERS)
        try:
            g["services"]["server"]["logging"] = verified_geoserver_logging(directory, meta)
        except (OSError, ValueError) as error:
            pair["issues"].append(f"GeoServer logging evidence rejected: {error}")
        if any(h[key] != g[key] for key in ("geobench_commit", "geobench_dirty", "dataset_sha256")):
            pair["issues"].append("harness or dataset provenance differs between servers")
        for role in ("database", "driver", "server"):
            keys = ("cpus", "memory_bytes") if role == "server" else ("cpus", "memory_bytes", "image_id")
            if any(h["services"][role][key] != g["services"][role][key] for key in keys):
                pair["issues"].append(f"{role} resources or shared image differ between servers")
        shapes = {}
        for server in SERVERS:
            audit = read_object(directory / f"{server}-response-shapes.json")
            if audit.get("server") != server:
                raise ValueError(f"{server} response-shape audit has incorrect server identity")
            shapes[server] = audited_shape_entries(audit, server)
            pins[server]["raster_source_sha256"] = (audit.get("raster_source") or {}).get("source_sha256")
            if manifest.get("source_sha256") and pins[server]["raster_source_sha256"] != manifest["source_sha256"]:
                pair["issues"].append(f"{server} raster source differs from manifest")
        if (remote and manifest.get("window_mode") == "aligned"
                and any(settings.get("per_product_warmup") for settings in tests.values())):
            from raster_product_checks import isolate

            report, failed_products, transport = isolate(directory, tests, report, shapes)
            if transport:
                pair["transport_failures"] = transport
                pair["issues"].append("pair report is invalid")
            elif failed_products:
                pair["failed_products"] = failed_products
        elif report.get("valid") is not True or report.get("invalid_runs") != {}:
            pair["issues"].append("pair report is invalid")
        pair["workload"] = tests
        pair["server_tuning"] = tuning
        pair["configuration_sha256"] = fingerprint([pins, tests, tuning])
        for track, settings in tests.items():
            selected = settings["selected_scenarios"]
            separate_drain = settings.get("separate_drain", False)
            if separate_drain is not manifest.get("separate_drain", False):
                raise ValueError(f"{track} drain accounting differs from manifest")
            if ("postgis_log_min_duration_statement" in manifest and
                    settings.get("postgis_log_min_duration_statement") != manifest["postgis_log_min_duration_statement"]):
                pair["issues"].append(f"{track} database statement logging differs from manifest")
            timeout = settings.get("timeout_seconds", 60)
            if type(timeout) is not int or not 1 <= timeout <= 60 or timeout != manifest.get("timeout_seconds", 60):
                pair["issues"].append(f"{track} timeout is invalid or differs from manifest")
            window_mode = settings.get("window_mode", "moving")
            if window_mode not in ("moving", "aligned") or window_mode != manifest.get("window_mode", window_mode):
                pair["issues"].append(f"{track} window mode is invalid or differs from manifest")
            if (settings.get("vus") != plan["vus"] or not isinstance(selected, list) or not selected
                    or len(set(selected)) != len(selected) or not positive(settings.get("scenario_duration_seconds"))):
                raise ValueError(f"invalid {track} settings or VUs differ from manifest")
            if planned is not None and planned.get(track) != selected:
                pair["issues"].append(f"{track} selected scenarios differ from manifest")
            for field, expected in (("warmup_duration_seconds", "warmup_seconds"),
                                    ("scenario_duration_seconds", "scenario_seconds")):
                if expected in manifest and settings.get(field) != manifest[expected]:
                    pair["issues"].append(f"{track} {field} differs from manifest")
            for server in SERVERS:
                if len(list(directory.glob(f"{server}-{track}-run[0-9]*.json"))) != 1 or not (
                    directory / f"{server}-{track}-run1.json"
                ).is_file():
                    pair["issues"].append(f"{server}/{track} lacks exactly one raw k6 run")
            pair["database_io"][track] = {s: io_receipt(directory, s, track) for s in SERVERS}
            for server, io in pair["database_io"][track].items():
                resources = sampled_resources(directory / "diagnostics" / server / "runtime-monitor.ndjson",
                                              server, io.get("from"), io.get("to"))
                if resources:
                    pair.setdefault("sampled_containers", {}).setdefault(track, {})[server] = resources
            for scenario in selected:
                key = f"{track}/{scenario}"
                pair["scenarios"][key] = block = collect_scenario(
                    report, shapes, track, scenario, window_mode, settings["scenario_duration_seconds"],
                    separate_drain=separate_drain, vus=settings["vus"])
                block["issues"].extend(pair.get("failed_products", {}).get(key, []))
            add_attempt_timings(pair, directory, track, selected)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        pair["issues"].append(str(exc))
    return pair


def summarize_group(profile, vus, pairs, planned):
    group = {"profile": profile, "vus": vus, "planned_pairs": len(pairs), "issues": [],
             "pairs": pairs, "scenarios": {}}
    if len({p.get("configuration_sha256") for p in pairs if p.get("configuration_sha256")}) > 1:
        group["issues"].append("source, image, harness, resource limits or workload settings changed across pairs")
    expected = {f"{track}/{scenario}" for track, names in planned.items() for scenario in names}
    for name in sorted(expected | {name for pair in pairs for name in pair["scenarios"]}):
        rows = [p["scenarios"].get(name) for p in pairs]
        valid = [row for pair, row in zip(pairs, rows) if not pair["issues"] and row and not row["issues"]]
        result = {"eligible_pairs": len(valid), "planned_pairs": len(pairs), "arms": {},
                  "audit_scopes": sorted({r["audit_scope"] for r in rows if r})}
        group["scenarios"][name] = result
        for server in SERVERS:
            arms = [row["arms"][server] for p, row in zip(pairs, rows)
                    if not p["issues"] and not group["issues"] and row and not row["arms"][server]["issues"]]
            result["arms"][server] = {
                key: distribution([a[section][key] for a in arms])
                for section, keys in (("metrics", METRICS), ("delivery", COUNTS + DRAIN_COUNTS)) for key in keys
                if arms and all(type(a[section].get(key)) in (float, int) and math.isfinite(a[section][key])
                                for a in arms)
            }
        if len(valid) != len(pairs):
            result["withheld"] = "one or more planned pairs is missing, invalid or lacks comparable products"
        elif group["issues"] or len({row["product_sha256"] for row in valid}) > 1:
            result["withheld"] = "pair configurations or audited products changed across blocks"
        else:
            result["honua_over_geoserver"] = {
                key: distribution([r["arms"]["honua"]["metrics"][key] / r["arms"]["geoserver"]["metrics"][key]
                                   for r in valid]) for key in ("p95", "rps")
            }
    group["database_io"] = {}
    for track in sorted(set(planned) | {t for p in pairs for t in p["database_io"]}):
        group["database_io"][track] = {}
        for server in SERVERS:
            blocks = [p["database_io"][track][server] for p in pairs if track in p["database_io"]
                      and p["database_io"][track][server]["status"] == "available"]
            io = {"available_blocks": len(blocks), "planned_blocks": len(pairs)}
            if len(blocks) == len(pairs) and not group["issues"] and all(not p["issues"] for p in pairs) and len({
                (b["window"], b["block_size"]) for b in blocks
            }) == 1:
                io.update(window=blocks[0]["window"], block_size=blocks[0]["block_size"],
                          database={k: distribution([b["database"][k] for b in blocks]) for k in IO_COUNTS})
            group["database_io"][track][server] = io
    return group


def summarize(manifest, root):
    plans = manifest["pairs"]
    if not isinstance(plans, list) or not plans:
        raise ValueError("manifest must include a non-empty pairs list")
    grouped = defaultdict(list)
    seen_paths = set()
    seen_pairs = set()
    for plan in plans:
        profile, vus, pair_id = (plan[key] for key in ("profile", "vus", "pair"))
        if not isinstance(profile, str) or not profile or type(vus) is not int or vus < 1 or type(pair_id) is not int or pair_id < 1:
            raise ValueError("each pair requires a profile, positive integer vus and positive integer pair")
        directory = (root / plan["results_dir"]).resolve()
        identity = (profile, vus, pair_id)
        if directory in seen_paths or identity in seen_pairs:
            raise ValueError("duplicate pair identity or results directory")
        seen_pairs.add(identity)
        seen_paths.add(directory)
        grouped[profile, vus].append(read_pair(directory, plan, manifest))
    groups = [summarize_group(profile, vus, sorted(pairs, key=lambda p: p["pair"]), manifest.get("scenarios", {}))
              for (profile, vus), pairs in sorted(grouped.items())]
    return {"groups": groups, "manifest": {k: v for k, v in manifest.items() if k != "pairs"},
            "scope": "Ranges and medians describe independent blocks. Ratios are paired Honua/GeoServer. "
                     "Rates divide completions by configured scenario seconds. With separate_drain, rates exclude "
                     "drained completions. Delivery totals, latency and validation include them. "
                     "PostGIS I/O covers the route probe when enabled, warmup, measured workload and drain. File-backed reader I/O is outside those counters."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = summarize(read_object(args.manifest), args.manifest.parent)
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
