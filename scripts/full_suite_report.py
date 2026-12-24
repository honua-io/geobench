#!/usr/bin/env python3
"""Build review tables only after the full suite verifier accounts for every cell."""

import argparse
import json
import math
import runpy
from collections import defaultdict
from pathlib import Path
from statistics import median

import full_suite as suite
from benchmark_config import (
    CACHE_ASSISTED,
    NO_HIT_OBSERVED,
    REMEMBERED_TOTALS_REASON,
    cache_tier_mismatch,
)
from error_budget import combine_counts
from error_disclosure import (
    WORKLOAD_PREFIX,
    describe_responsibility,
    describe_servers,
    responsibility,
)
from feature_contract import CACHE_ASSISTED_PROFILES
from feature_error_budget import leads_within_error_bound


def distribution(values):
    return {"min": min(values), "median": median(values), "max": max(values)}


def summarize(pairs, repetitions):
    suite.require(set(pairs) == set(range(1, repetitions + 1)), "missing or extra pair")
    result = {}
    for pair in pairs.values():
        suite.require(pair.keys() == set(suite.SERVERS), "incomplete pair")
        suite.require(all(type(x) in (int, float) and math.isfinite(x) and x > 0
                          for metrics in pair.values() for x in metrics.values()), "invalid metric")
    for name in ("rps", "p95"):
        for server in suite.SERVERS:
            result.setdefault(server, {})[name] = distribution([pair[server][name] for pair in pairs.values()])
        ratios = [pair["honua"][name] / pair["geoserver"][name] for pair in pairs.values()]
        result.setdefault("honua_over_geoserver", {})[name] = distribution(ratios)
    return result


def error_disclosure(runs):
    """Disclose the errors of a row and the leads that they could explain. runs holds the scored rows of each server."""
    if not any(row["explicit_errors"]["errors"] for rows in runs.values() for row in rows):
        return {}
    return {"explicit_errors": {server: combine_counts(row["explicit_errors"] for row in rows) for server, rows in runs.items()},
            "leads_within_error_bound": leads_within_error_bound(runs)}


def feature_shape(metrics):
    """Name the metrics of a standard row like those of a feature row."""
    def shaped(row):
        return {"throughput": row["rps"], **{name: row[name] for name in ("p50", "p95", "p99")}}

    result = {"throughput": metrics["rps"], "latency_ms": shaped(metrics), "explicit_errors": metrics["explicit_errors"]}
    return {**result, "error_bound": shaped(metrics["error_bound"])} if "error_bound" in metrics else result


def over_budget_benchmarks(verdicts, index, root):
    """Add the medians of the other server to the verdict on each planned standard cell."""
    rows = {}
    for name, verdict in verdicts.items():
        track, scenario = name.removeprefix("benchmark-").split("/", 1)
        directories = [root / directory for directory in index["benchmark"]
                       if track in suite.load(root / directory / "benchmark-metadata.json")["tests"]]
        # A workload is part of a planned cell, not a cell of its own.
        others = [] if scenario.startswith(WORKLOAD_PREFIX) else [s for s in suite.SERVERS if s not in verdict["responsible"]]
        measured = {server: [suite.benchmark_metrics(directory, track, scenario, server) for directory in directories]
                    for server in others}
        rows[name] = {**verdict, "measured": {server: {key: median(run[key] for run in runs) for key in ("rps", "p95")}
                                              for server, runs in measured.items()}}
        del rows[name]["reasons"]
    return rows


def over_budget_rows(index, root):
    """Return each feature comparison that a server's explicit errors made invalid, with the measurement of the other server."""
    rows = {}
    for directory in index["feature"]:
        manifest, report = (suite.load(root / directory / name) for name in ("campaign.json", "report.json"))
        job = suite.feature_id(manifest["protocol"], manifest["corpus_key"])
        for row in report.get("invalid_rows", []):
            cells = report["scenarios"].get(row["scenario"], {})
            measured = {server: cells[server]["summary_of_repetitions"] for server in row["servers"]
                        if server not in row["responsible"] and server in cells}
            rows[f"{job}/{row['scenario']}"] = {
                "verdict": "invalid", "responsible": row["responsible"], "explicit_errors": row["explicit_errors"],
                "measured": {server: {"rps": summary["throughput"]["median"], "p95": summary["p95"]["median"]}
                             for server, summary in measured.items()}}
    return rows


def measurements(index, root, eligible):
    """Keep each repetition paired, even when deployments are interleaved."""
    pairs = defaultdict(lambda: defaultdict(dict))
    rows = {}
    repetitions = defaultdict(int)
    errors = defaultdict(lambda: defaultdict(list))

    def record(cell, rep, server, rps, p95):
        if cell in eligible:
            pair = pairs[cell][rep]
            suite.require(server not in pair, f"duplicate {cell} pair {rep} {server}")
            pair[server] = {"rps": rps, "p95": p95}

    for directory in index["benchmark"]:
        results = suite.load(root / directory / "report.json")["results"]
        for track, scenarios in results["honua"].items():
            repetitions[track] += 1
            for scenario in scenarios:
                cell = f"benchmark-{track}/{scenario}"
                if cell not in eligible:
                    continue
                for server in suite.SERVERS:
                    metrics = suite.benchmark_metrics(root / directory, track, scenario, server)
                    record(cell, repetitions[track], server,
                           metrics["rps"], metrics["p95"])
                    if "explicit_errors" in metrics:
                        errors[cell][server].append(feature_shape(metrics))
    for directory in index["feature"]:
        manifest = suite.load(root / directory / "campaign.json")
        job = suite.feature_id(manifest["protocol"], manifest["corpus_key"])
        for attempt in suite.load(root / directory / "report.json")["attempts"]:
            for scenario, row in attempt["rows"].items():
                cell = f"{job}/{scenario}"
                # A failed window can have no usable latency or throughput. Exclude
                # every pair for that scenario, including otherwise clean attempts.
                if cell not in eligible:
                    continue
                record(cell, attempt["repetition"], attempt["server"],
                       row["throughput"], row["latency_ms"]["p95"])
                if "explicit_errors" in row:
                    errors[cell][attempt["server"]].append(row)
    for directory in index["wms_replay"]:
        mode = "moving" if suite.load(root / directory / "summary.json")["moving"] else "fixed"
        for block in suite.load(root / directory / "blocks.json"):
            cell = f"wms-{mode}/{block['product']}/vu{block['clients']}"
            record(cell, block["repeat"], block["arm"], block["passed_s"], block["p95_ms"])
    for cell, series in pairs.items():
        count = suite.PLAN["wms_replay"]["repetitions"] if cell.startswith("wms-") else suite.REPETITIONS
        rows[cell] = {"pairs": count, **summarize(series, count), **error_disclosure(errors[cell])}

    # Preserve the raster verifier's own per-pair treatment of product equivalence.
    for manifest in index["raster"]:
        path = root / manifest
        summarize_raster = runpy.run_path(str(suite.HERE / "summarize-raster-pairs.py"))["summarize"]
        for group in summarize_raster(suite.load(path), path.parent)["groups"]:
            for name, result in group["scenarios"].items():
                cell = f"raster/{name}/vu{group['vus']}"
                if cell in eligible:
                    rows[cell] = {"pairs": result["eligible_pairs"], **result["arms"],
                                  "honua_over_geoserver": result["honua_over_geoserver"]}
                    samples = {s: suite.raster_latencies(path.parent, group, name, s) for s in suite.SERVERS}
                    samples["honua_over_geoserver"] = [
                        a / b for a, b in zip(samples["honua"], samples["geoserver"], strict=True)]
                    for key, values in samples.items():
                        rows[cell][key] = {**rows[cell][key], "p95": {"blocks": len(values), **distribution(values)}}
    suite.require(rows.keys() == eligible, "verified evidence does not cover the expected result rows")
    return rows


TITLES = {
    "benchmark-attribute-filter": "Filtering points by attribute",
    "benchmark-spatial-bbox": "Finding points in a rectangle",
    "benchmark-pagination": "Paging through feature results",
    "benchmark-concurrent": "Mixed point searches",
    "benchmark-wfs-getfeature": "WFS feature downloads",
    "benchmark-wfs-filtered": "WFS searches by attribute",
    "benchmark-wms-getmap": "WMS maps of points",
    "benchmark-wms-reprojection": "WMS maps in a different projection",
    "benchmark-wms-getfeatureinfo": "WMS feature lookup by map position",
    "benchmark-wms-filtered": "WMS maps filtered by attribute with CQL",
    "benchmark-wmts": "WMTS repeated tile requests",
    "benchmark-mvt-tiles": "Vector tiles by zoom level",
    "benchmark-geoservices-export": "GeoServices REST map export",
    "benchmark-geoservices-query": "GeoServices REST point searches",
    "benchmark-geoservices-identify": "GeoServices REST feature identification",
    "benchmark-geoservices-pbf": "GeoServices REST binary feature downloads",
    "feature-ogc": "OGC API Features ordered point searches",
    "feature-ogc-v2": "OGC API Features on parcels, roads and boundaries",
    "feature-gsr": "GeoServices REST ordered point searches",
    "feature-gsr-v2": "GeoServices REST on parcels, roads and boundaries",
    "feature-wms": "WMS maps and feature lookups under sustained load",
    "wcs": "WCS coverage downloads",
    "cog-export": "GeoTIFF export through ImageServer and WCS",
    "wms-fixed": "WMS imagery at one location",
    "wms-moving": "WMS imagery at changing locations",
}

NOTES = {
    "benchmark-wmts": ("This measures tile delivery. It includes each server’s native tile caching "
                       "behavior and cannot isolate rendering speed."),
    "benchmark-mvt-tiles": ("This measures delivery through VectorTileServer and GeoWebCache TMS. "
                            "The encoders can include different features beyond the tile edge. "
                            "Compression also differs."),
    "benchmark-wms-getfeatureinfo": "Hit testing near a symbol edge can select different features.",
    "benchmark-wms-filtered": "Both servers received CQL_FILTER. These timings do not cover XML FILTER.",
    "feature-wms": ("Feature lookup uses each server’s native hit test. Selection and returned "
                    "geometry can differ even at the same map position."),
    "cog-export": ("Both responses must have the same georeferenced pixels. The test does "
                   "not require cloud-optimized file layout."),
}


def feature_reason(server, scenario, failures, passed):
    """Separate observations on a request from a failure of its shared preflight."""
    label = {"honua": "Honua", "geoserver": "GeoServer"}[server]
    if scenario in passed:
        details = ", ".join(f"{r['id']}: {r['failure']}" for r in failures if "id" in r)
        return f"{label} passed this request but failed the shared feature checks" + (f" ({details})" if details else "")
    for failure in failures:
        if failure.get("id") != scenario:
            continue
        if failure["failure"] == "wrong feature count" and {"expected", "returned"} <= failure.keys():
            return (f"{label} returned {failure['returned']:,} features. "
                    f"The expected count was {failure['expected']:,}")
        return f"{label} failed this request ({failure['failure']})"
    details = ", ".join(sorted({r["failure"] for r in failures}))
    return f"{label} failed the shared feature checks ({details})"


def additional_reasons(entry):
    names = {"honua": "Honua", "geoserver": "GeoServer"}
    return [f"{names[failure['server']]} passed the response checks. {failure['detail']}"
            for failure in entry.get("additional_failures", [])]


def reason(cell, coverage, *, supplemental=False):
    family, scenario = cell.split("/", 1)
    reasons = []
    controls = coverage.get("feature_control")
    if family == "feature-ogc-v2" and controls and not controls["repeat"]["passed"]:
        reasons.append(f"Calibration failed on the original run ({controls['original']['step']}) "
                       f"and the repeat ({controls['repeat']['step']}). Timing did not start")
    if cell in coverage.get("untimed", {}):
        reasons.append(coverage["untimed"][cell])
    for entry in coverage.get("unsupported", []):
        if entry["job"] == family and scenario in entry["scenarios"] and entry["reason"] not in reasons:
            reasons.append(entry["reason"])
    for entry in coverage.get("invalid_feature", []):
        if entry["job"] == family and scenario in entry["scenarios"]:
            for server, failures in entry["failures"].items():
                passed = entry.get("passed_requests", {}).get(server, [])
                reasons.append(feature_reason(server, scenario, failures, passed))
    for entry in coverage.get("fatal_feature", []):
        if entry["job"] == family and scenario in entry["scenarios"]:
            for failure in entry.get("honua_failures", []):
                reasons.append(f"Honua failed {failure['id']} ({failure['failure']})")
            requests = {r.get("request") for r in entry["failures"]}
            if len(requests) == 1 and None not in requests and scenario not in requests:
                reasons.append(f"The shared GeoServer preflight stopped at {requests.pop()}")
            pages = [r for r in entry["failures"] if "returned" in r]
            heaps = len(entry["failures"]) - len(pages)
            if heaps:
                times = "two separate preflights" if heaps == 2 else "one preflight"
                reasons.append(f"GeoServer ran out of Java heap memory in {times}")
            repeated = len(pages) == 2 and pages[0]["expected"] == pages[1]["expected"] and (
                pages[0]["returned"] == pages[1]["returned"])
            for page in pages[:1] if repeated else pages:
                reasons.append(f"GeoServer received a request for {page['expected']:,} parcels "
                               f"and returned {page['returned']:,}" + (" in both preflights" if repeated else ""))
    for entry in coverage.get("invalid_feature", []) + coverage.get("fatal_feature", []):
        if entry["job"] == family and scenario in entry["scenarios"]:
            reasons.extend(additional_reasons(entry))
    for entry in coverage.get("invalid_raster", []):
        servers = entry["failed"].get(scenario.rsplit("/", 1)[0]) if family == "raster" else None
        if servers:
            reasons.append(f"{', '.join(servers)} returned pixels that differed from the source")
    if cell in coverage.get("invalid_measurements", {}):
        reasons.extend(coverage["invalid_measurements"][cell])
    key = "invalid_supplemental_calibrations" if supplemental else "invalid_calibrations"
    for row in coverage.get(key, []):
        if row["job"].startswith("benchmark-"):
            matched = family.removeprefix("benchmark-") in suite.PLAN["benchmark"]["calibration_families"][row["track"]]
        else:
            matched = row["job"] == family and scenario.rsplit("/", 1)[0] == row["scenario"]
        if matched and (not supplemental or cell.endswith(f"/vu{row['vus']}")):
            load = " at 1 client" if row.get("vus") == 1 else (
                f" at {row['vus']} clients" if "vus" in row else f" for {row['track']}")
            if row.get("rps_delta_pct") is None or row.get("p95_delta_pct") is None:
                if row.get("details"):
                    reasons.extend(f"Generator trial{load} failed ({detail})" for detail in row["details"])
                else:
                    reasons.append(f"Invalid generator trial{load}")
            else:
                server = {"honua": "Honua", "geoserver": "GeoServer"}[row["server"]]
                reasons.append(f"{server} exceeded the 5% generator tolerance{load} "
                               f"({row['rps_delta_pct']:+.2f}% rate, {row['p95_delta_pct']:+.2f}% p95)")
    return ". ".join(dict.fromkeys(reasons))


def cache_tier(job):
    # Both tracks exercise native routes. Warmup alone does not establish
    # identical caching behavior on those routes.
    if job in ("benchmark-wmts", "benchmark-mvt-tiles"):
        return "native_tile_delivery"
    # The verifier requires every feature campaign to use the planned profile.
    if job.startswith("feature-") and suite.PLAN["feature"]["honua_profile"] in CACHE_ASSISTED_PROFILES:
        return CACHE_ASSISTED
    return "baseline"


def review(path, *, replay_workers=1):
    coverage = suite.verify(path, replay_workers=replay_workers)
    suite.require(coverage["accounted"], f"unresolved evidence: {coverage['issues']}, {coverage['unaccounted']}")
    cells = {f"{job['id']}/{scenario}": clients for job in suite.inventory()["jobs"]
             for scenario, clients in job["scenarios"].items()}
    unavailable = set(coverage["unsupported_cells"])
    invalid = set(coverage["invalid_cells"])
    untimed = set(coverage.get("untimed", {}))
    eligible = cells.keys() - unavailable - invalid - untimed
    suite.require(len(eligible) == coverage["covered"] and len(cells) == coverage["planned"],
                  "inconsistent coverage totals")
    qualified = set(coverage.get("supplemental_qualified_cells", []))
    withheld = set(coverage.get("supplemental_withheld_cells", []))
    suite.require(qualified.isdisjoint(withheld) and (qualified | withheld) <= cells.keys() - unavailable,
                  "inconsistent supplemental coverage")
    index = suite.load(path)
    rows = measurements(index, path.parent, eligible | qualified)
    benchmark_verdicts = coverage.get("over_budget_benchmarks", {})
    over_budget = {**over_budget_rows(index, path.parent),
                   **over_budget_benchmarks(benchmark_verdicts, index, path.parent)}

    def table(passed, excluded, *, supplemental=False):
        results = {}
        for name, clients in cells.items():
            context = {"clients": clients, "cache_tier": cache_tier(name.split("/", 1)[0])}
            if name.startswith("feature-ogc-v2/") and "v2_ogc_work_mem_mib" in coverage:
                context["v2_ogc_work_mem_mib"] = coverage["v2_ogc_work_mem_mib"]
            if name in passed:
                results[name] = {**context, "status": "compared", **rows[name]}
            elif status := next((status for status, names in excluded.items() if name in names), None):
                explanation = reason(name, coverage, supplemental=supplemental)
                suite.require(explanation, f"missing exclusion reason for {name}")
                results[name] = {**context, "status": status, "reason": explanation, **over_budget.get(name, {})}
        return results

    primary = table(eligible, {"withheld": invalid, "unsupported": unavailable, "untimed": untimed})
    additional = table(qualified, {"withheld": withheld}, supplemental=True)
    shared = coverage.get("shared_raster_requests", [])
    flag_conflicts(primary, additional, shared)
    flag_endpoint_differences(primary, coverage.get("tile_cache_tiers", {}))
    report = {"accounted": coverage["accounted"], "complete": coverage["complete"],
              "planned": len(cells), "compared": len(eligible),
              "diagnostic": sum("diagnostic_reason" in row for row in primary.values()), "cells": primary,
              "invalid_by_responsible_server": responsibility(over_budget.values()),
              "over_budget_workloads": {name: verdict for name, verdict in benchmark_verdicts.items() if name not in cells},
              "supplemental": additional, "shared_raster_requests": shared,
              "feature_control": coverage.get("feature_control")}
    if "v2_ogc_work_mem_mib" in coverage:
        report["v2_ogc_work_mem_mib"] = coverage["v2_ogc_work_mem_mib"]
    return coverage, report


def build(path):
    return review(path)[1]


def flag_endpoint_differences(primary, tile_tiers):
    """Retain native behavior timings but keep them out of equal-work claims.

    A track without recorded and verified tiers has an unknown tier.
    """
    for name, row in primary.items():
        if row["status"] != "compared":
            continue
        tiers = tile_tiers.get(name.split("/", 1)[0].removeprefix("benchmark-"))
        if cache_tier(name.split("/", 1)[0]) == CACHE_ASSISTED:
            row["diagnostic_reason"] = REMEMBERED_TOTALS_REASON
        elif mismatch := cache_tier_mismatch(tiers):
            row["diagnostic_reason"] = mismatch
        elif name.startswith("benchmark-mvt-tiles/"):
            row["diagnostic_reason"] = "Vector tiles can differ in edge features and compression"
        elif name.startswith("benchmark-wmts/") and (not tiers or tiers.keys() < set(suite.SERVERS) or NO_HIT_OBSERVED in tiers.values()):
            row["diagnostic_reason"] = "WMTS includes each server’s native caching behavior. The cache tiers are unknown"
        elif name.startswith(("benchmark-wms-getfeatureinfo/", "feature-wms/wms-getfeatureinfo-",
                            "feature-wms/mixed:")):
            row["diagnostic_reason"] = "Includes a map lookup with server-specific feature selection"
        elif name.startswith("benchmark-geoservices-identify/"):
            row["diagnostic_reason"] = "Identify checks features against the fixture. The servers can differ within one pixel of the search edge"


def flag_conflicts(primary, additional, shared):
    """Keep both original verdicts and identify timings with conflicting evidence."""
    for name, row in primary.items():
        if row["status"] != "compared":
            continue
        if name in additional and additional[name]["status"] == "withheld":
            row["cautions"] = ["The extra check at this client count failed"]
    for group in shared:
        for name in group:
            others = sorted(set(group) - {name})
            for rows in (primary, additional):
                if name not in rows or rows[name]["status"] != "compared":
                    continue
                # A separate protocol can reuse the exact same GeoServer request.
                # Preserve the original pair, but show the conflicting evidence.
                for other in others:
                    if (primary[other]["status"] != "compared" or
                            (other in additional and additional[other]["status"] != "compared")):
                        rows[name].setdefault("cautions", []).append(
                            f"The same GeoServer request appears in {other}, which failed a check")


def control_lines(controls):
    decision = ("The repeat passed. Only the repeat supplied timings." if controls["repeat"]["passed"] else
                "The repeat also failed. All complex OGC timings are withheld.")
    stopped = [name for name in ("original", "repeat") if controls[name].get("step") == "isolated-honua"]
    if len(stopped) == 2:
        scope = ("Both calibrations stopped at Honua’s isolated load test. "
                 "All three GeoServer rows cover only the monitoring overhead check.")
    elif stopped:
        trial = "initial calibration" if stopped == ["original"] else "repeat"
        scope = (f"The {trial} stopped at Honua’s isolated load test. "
                 "The GeoServer figures for that attempt and the pooled figures cover only monitoring overhead.")
    else:
        scope = ""
    lines = ["## Complex OGC search controls", "",
             f"The initial calibration failed. Both servers repeated the checks under the same settings. {decision}",
             "", ("The table shows the largest absolute difference between control medians. "
             "The limit is 5% for each metric. Pooled values use only controls available in both attempts "
             "and have no effect on the decision. A dash means the comparison was unavailable."), "",
             *([scope, ""] if scope else []),
             "| Attempt | Server | Request rate | p95 latency |",
             "| --- | --- | ---: | ---: |"]
    for label, servers in (("Initial", controls["original"]["servers"]),
                           ("Repeat", controls["repeat"]["servers"]),
                           ("Pooled", controls["pooled_sensitivity"])):
        for name, title in (("honua", "Honua"), ("geoserver", "GeoServer")):
            deltas = servers.get(name, {}).get("deltas_pct", {})
            fields = []
            for key in ("throughput", "p95"):
                values = [abs(d[key]) for d in deltas.values() if d.get(key) is not None]
                fields.append(f"{max(values):.3f}%" if values else "—")
            lines.append(f"| {label} | {title} | {fields[0]} | {fields[1]} |")
    return [*lines, ""]


def markdown(report):
    counts = {status: sum(cell["status"] == status for cell in report["cells"].values())
              for status in ("unsupported", "withheld", "untimed")}
    lines = ["# AWS comparison for review", "",
             (f"Of {report['planned']} planned workload and client combinations, "
             f"{report['compared']} passed the primary checks. "
             f"{counts['withheld']} were withheld and {counts['unsupported']} were unsupported."
             + (f" {counts['untimed']} had no timing because their campaign stopped first." if counts["untimed"] else "")), "",
             ("The bounded baseline uses three to six connections per database pool. "
              "Honua allows six concurrent queries. GeoServer allows six connections to the data store. "
              "Tile delivery uses each product’s own caching behavior and is reported separately."), "",
             ("Each row shows the median requests per second and the median time in milliseconds "
             "by which 95% of requests finished in a run. More requests per second and lower times are better."), "",
             ("The ratio divides Honua throughput by GeoServer throughput within each pair. "
             "The table shows the median ratio and the full range across pairs. "
             "A range crossing 1 means the faster server changed between runs. "
             "These ranges describe observed variation, without estimating statistical significance."), ""]
    if invalid := [row for row in report["cells"].values() if row.get("verdict") == "invalid"]:
        lines.extend([(f"{describe_responsibility(invalid)} These servers exceeded the explicit error budget. "
                       "Such a row has no winner, and the table keeps the measurement of the other server."), ""])
    if workloads := report.get("over_budget_workloads"):
        lines.extend([(f"{describe_responsibility(workloads.values())} These counts cover single workloads of the mixed point "
                       "searches. A workload over the budget has no winner, also when its client count as a whole is within it."), "",
                      *(f"- `{name}`: {'; '.join(row['reasons'])}" for name, row in workloads.items()), ""])
    cautions = sum(bool(row.get("cautions")) for row in report["cells"].values())
    if report.get("shared_raster_requests"):
        lines.extend([("The primary raster and imagery tables require a successful generator test at "
                       "16 clients. A generator failure can exclude all three client counts. "
                       "TIFF failure counts include warmup requests. Count each failed trial once, "
                       "even if several rows cite it."), ""])
        lines.extend([("GeoServer received identical requests in some WCS and ImageServer comparisons. "
                      "These rows share a reference workload and cannot count as independent results."), ""])
    if cautions:
        lines.extend([(f"**{cautions} primary comparisons have conflicting evidence.** "
                      "An extra control at the same client count or a test using the same GeoServer request "
                      "failed a check. Keep the marked timings for diagnosis only."), ""])
    native = sum(bool(row.get("diagnostic_reason")) for row in report["cells"].values())
    if native:
        lines.extend([(f"**{native} rows measure different server behavior.** Map lookups can return "
                       "different features, including in mixed WMS requests. Tile rows can compare "
                       "different cache tiers or tile contents. Keep these "
                       "timings separate from comparisons of equivalent work."), ""])
    if controls := report.get("feature_control"):
        lines.extend(control_lines(controls))
    lines.extend(table_lines(report["cells"]))
    if report.get("supplemental"):
        checks = report["supplemental"]
        count = sum(row["status"] == "compared" for row in checks.values())
        lines.extend(["", "## Additional checks at one and four clients", "",
                      (f"{count} of {len(checks)} combinations passed the checks at their own client count. "
                       "These rows reuse the same measurements with separate generator controls at each load. "
                       "They do not change the primary results or count as additional workloads.")])
        lines.extend(table_lines(checks, level="###"))
    return "\n".join(lines) + "\n"


def format_ratio(value):
    # Several thousand cached responses can take as long as a single render.
    return f"{value:.3g}" if value < 0.01 else f"{value:.3f}"


def table_lines(cells, level="##"):
    lines = []
    previous = None
    notes = {}

    def explain(note):
        note = " ".join(note.split()).replace("|", "&#124;")
        if len(note) <= 96:
            return note
        return f"see note {notes.setdefault(note, len(notes) + 1)}"

    def finish_table():
        if notes:
            lines.append("")
            lines.extend(f"{number}. {note}" for note, number in notes.items())
            notes.clear()

    for name, row in cells.items():
        family, scenario = name.split("/", 1)
        if family == "raster":
            family, scenario = scenario.split("/", 1)
        if previous != family:
            finish_table()
            previous = family
            tier = {"native_tile_delivery": "Native tile delivery", "baseline": "Baseline with warm service state",
                    CACHE_ASSISTED: "Cache-assisted product track"}
            lines.extend(["", f"{level} {TITLES[family]}", "", f"*{tier[row['cache_tier']]}*", ""])
            if "v2_ogc_work_mem_mib" in row:
                lines.extend([f"Both databases used PostgreSQL `work_mem` of {row['v2_ogc_work_mem_mib']} MiB.", ""])
            if family in NOTES:
                lines.extend([NOTES[family], ""])
            lines.extend([
                          ("| Workload | Clients | Pairs | Honua req/s | GeoServer req/s | Honua p95 ms | "
                          "GeoServer p95 ms | Ratio (range) |"),
                          "|---|---:|---:|---:|---:|---:|---:|---:|"])
        scenario = scenario.split("/vu")[0].split(":vus:")[0]
        if family == "benchmark-concurrent":
            scenario = "mixed"
        prefix = f"| {scenario} | {row['clients']} |"
        if row["status"] != "compared":
            note = explain(row["reason"])
            values = [f"{row['measured'][server][key]:,.2f}" if server in row.get("measured", {}) else
                      "failed" if server in row.get("responsible", ()) else "—" for key in ("rps", "p95") for server in suite.SERVERS]
            lines.append(f"{prefix} — | {' | '.join(values)} | {row['status']} ({note}) |")
            continue
        values = [row[server][key]["median"] for key in ("rps", "p95") for server in suite.SERVERS]
        ratio = row["honua_over_geoserver"]["rps"]
        metrics = " | ".join(f"{v:,.2f}" for v in values)
        warning = ""
        reasons = list(row.get("cautions", []))
        if withheld := row.get("leads_within_error_bound"):
            reasons.append(f"The lead in {' and '.join(withheld)} is within the error bound of the leading server")
        if row.get("diagnostic_reason"):
            reasons.append(row["diagnostic_reason"])
        if reasons:
            warning = " **Diagnostic only** (" + explain(". ".join(reasons)) + ")"
        if "explicit_errors" in row:
            warning += " " + explain(f"Explicit errors: {describe_servers(row['explicit_errors'])}")
        lines.append(f"{prefix} {row['pairs']} | {metrics} | {format_ratio(ratio['median'])}× "
                     f"({format_ratio(ratio['min'])}–{format_ratio(ratio['max'])}){warning} |")
    finish_table()
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("--replay-workers", type=int, choices=range(1, 11), default=1,
                        help="parallel processes for offline feature evidence checks (default 1)")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="include ranges for all metrics")
    output.add_argument("--review-dir", type=Path, metavar="NEW_DIR",
                        help="write private coverage, JSON and Markdown together after one verification")
    args = parser.parse_args(argv)
    dest = args.review_dir
    if dest is not None and dest.exists():
        parser.error("--review-dir requires a new directory")
    coverage, report = review(args.index, replay_workers=args.replay_workers)
    if dest is None:
        print(json.dumps(report, indent=2, allow_nan=False) if args.json else markdown(report), end="\n" if args.json else "")
        return
    files = {"review.json": json.dumps(coverage, indent=2, allow_nan=False) + "\n",
             "report.json": json.dumps(report, indent=2, allow_nan=False) + "\n",
             "report.md": markdown(report)}
    dest.mkdir(mode=0o700)
    for name, text in files.items():
        (dest / name).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
