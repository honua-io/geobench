#!/usr/bin/env python3
"""Compare matched generator capacity trials. A passing product requires both arms."""
import argparse
import copy
import hashlib
import json
import math
from pathlib import Path

from evidence_json import unique_json
from geoserver_logging import require_geoserver_logging

ARMS = ("honua", "geoserver")
THRESHOLD = 5.0


def checked(test, reason):
    if not test:
        raise ValueError(reason)


def generator(config, cpus):
    checked(config.pop("cpus") == cpus and config["memory_bytes"] == 4 * 1024**3 and
            config["mode"] == "ssh" and config["generator_host"] and config["sut_host"],
            f"invalid isolated generator for {cpus} CPU trial")
    return config


def wms_trial(summary, cpus):
    config = generator(summary["generator"], cpus)
    identity = config["identity"]
    allowed = identity["available"]
    checked(len(allowed) >= 8 and allowed == sorted(set(allowed)) and identity.pop("affinity") == allowed[:cpus]
            and identity["address_space_bytes"] == config["memory_bytes"]
            and identity["boot_id"] and config["sut_boot_id"] and identity["boot_id"] != config["sut_boot_id"],
            "missing independent WMS generator or capacity proof")
    for phase in ("resources_before", "resources_after"):
        server = summary[phase]["geoserver"]
        opts = server.get("settings", {}).get("EXTRA_JAVA_OPTS", "")
        require_geoserver_logging(server["logging"], extra_java_opts=opts)
    checked(summary["resources_before"] == summary["resources_after"] and not summary["resource_errors"],
            "WMS server resources changed")
    checked(summary["repetitions"] >= 5 and summary["repetitions"] % 2 == 0, "WMS trials require balanced repeats")
    pins = {key: summary[key] for key in ("source_sha256", "bases", "moving", "generator", "clients",
            "shared_replay_sha256", "replay_sha256", "repetitions", "attempts_per_block", "warm_per_client",
            "resources_before")}
    rows = {}
    for cell in summary["cells"]:
        key = cell["product"], cell["clients"]
        checked(key not in rows and key[1] in pins["clients"], "duplicate or unexpected WMS cell")
        valid = cell["qualified"] is True and not cell["withheld_reasons"]
        rows[key] = (valid, cell["arms"], ("passed_s", "p95_ms"), None)
    return pins, rows


def geotiff_trial(summary, cpus):
    pins = summary["manifest"]
    pins.pop("campaign")
    config = generator(pins["generator"], cpus)
    rows = {}
    for group in summary["groups"]:
        vus = group["vus"]
        count = group["planned_pairs"]
        checked(not group["issues"] and count == len(group["pairs"]) and count >= 5, "invalid GeoTIFF trial group")
        expected = {(track + "/" + name) for track, names in pins["scenarios"].items() for name in names}
        checked(set(group["scenarios"]) == expected, "incomplete GeoTIFF trial coverage")
        failed_pair = False
        failed_products = set()
        for pair in group["pairs"]:
            opts = pair["server_tuning"].get("geoserver", {}).get("extra_java_opts", "")
            require_geoserver_logging(pair["provenance"]["geoserver"]["services"]["server"]["logging"],
                                      extra_java_opts=opts)
            for name, reasons in pair.get("failed_products", {}).items():
                checked(name in expected and reasons and pair["scenarios"][name]["issues"],
                        "unexplained product failure in GeoTIFF calibration")
                failed_products.add(name)
            if pair["issues"]:
                # Keep an explicit failure for every affected arm. A malformed
                # or incomplete trial cannot explain missing calibration rows.
                errors = [product["arms"][arm]["delivery"]["errors"]
                          for product in pair["scenarios"].values() for arm in ARMS]
                checked(pair["issues"] == ["pair report is invalid"] and set(pair["scenarios"]) == expected
                        and all(type(value) is int and value >= 0 for value in errors)
                        and (any(errors) or pair.get("transport_failures")),
                        "ineligible GeoTIFF calibration pair")
                failed_pair = True
            for arm in ARMS:
                driver = pair["provenance"][arm]["services"]["driver"]
                checked(driver.pop("cpus") == cpus and driver["mode"] == "ssh"
                        and driver["memory_bytes"] == config["memory_bytes"]
                        and driver["configured_image"] == config["k6_image"]
                        and driver["generator_engine_cpus"] >= 8 and driver["topology_sha256"],
                        "missing independent k6 generator or capacity proof")
            trial = (group["profile"], count, pair["provenance"], pair["workload"], pair["server_tuning"])
            checked(pins.setdefault(f"vu{vus}", trial) == trial, "GeoTIFF trial configuration changed")
        for name, scenario in group["scenarios"].items():
            key = name, vus
            checked(key not in rows, "duplicate GeoTIFF cell")
            valid = (not failed_pair and name not in failed_products and scenario["eligible_pairs"] == count
                     and "honua_over_geoserver" in scenario)
            product = group["pairs"][0]["scenarios"][name]["product_sha256"] if valid else None
            rows[key] = (valid, scenario["arms"], ("rps", "p95"), product)
    return pins, rows


def delta(left, right):
    if not all(type(x) in (float, int) and math.isfinite(x) and x > 0 for x in (left, right)):
        raise ValueError("invalid metric")
    return (right - left) * 100.0 / left


def compare(four, eight):
    report = {"eligible": False, "threshold_pct": THRESHOLD, "issues": [], "rows": []}
    try:
        trial = wms_trial if "cells" in four else geotiff_trial
        baseline, a = trial(copy.deepcopy(four), 4)
        expanded, b = trial(copy.deepcopy(eight), 8)
        checked(a and a.keys() == b.keys(), "trial products or load levels differ")
        checked(baseline == expanded, "trial settings, audited products or provenance differ")
        for key in sorted(a):
            for server in ARMS:
                row = {"scenario": key[0], "vus": key[1], "server": server, "eligible": False,
                       "rps_delta_pct": None, "p95_delta_pct": None}
                report["rows"].append(row)
                try:
                    checked(a[key][0] and b[key][0], "ineligible trial cell")
                    checked(a[key][3] == b[key][3], "trial product differs")
                    for metric, field in zip(a[key][2], ("rps_delta_pct", "p95_delta_pct"), strict=True):
                        row[field] = delta(a[key][1][server][metric]["median"], b[key][1][server][metric]["median"])
                    checked(max(abs(row["rps_delta_pct"]), abs(row["p95_delta_pct"])) <= THRESHOLD,
                            "generator sensitivity above threshold")
                    row["eligible"] = True
                except (KeyError, ValueError, TypeError) as exc:
                    report["issues"].append(f"{key[0]} VU{key[1]} {server} {exc}")
        report["eligible"] = not report["issues"]
    except (AttributeError, KeyError, ValueError, TypeError, IndexError) as exc:
        report["issues"].append(str(exc))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("four", type=Path)
    parser.add_argument("eight", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = [p.read_bytes() for p in (args.four, args.eight)]
    report = compare(*(unique_json(content, "calibration") for content in raw))
    report["inputs"] = [hashlib.sha256(content).hexdigest() for content in raw]
    args.output.write_text(json.dumps(report, allow_nan=False, indent=2) + "\n")
    return 0 if report["eligible"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
