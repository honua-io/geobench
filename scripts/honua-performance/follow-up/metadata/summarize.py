"""Aggregate normalized SQL timings without publishing statement text."""

import csv
import json
import statistics
import sys
from pathlib import Path

GROUPS = ("role_masks", "all_masks", "row_policies", "connection_registry", "features", "config_generation")
LABELS = ("idle", "equality1", "prefix1", "bbox1", "bbox2", "prefix2", "equality2")


def classify(query):
    sql = " ".join(query.lower().replace('"', "").split())
    if "from honua.rbac_field_mask_policies " in sql and sql.startswith("select policy_id,"):
        return "role_masks" if " and (role = " in sql else "all_masks"
    if sql.startswith("select policy_id,") and "from honua.rbac_rls_policies " in sql:
        return "row_policies"
    if sql.startswith("select connection_id,") and "from honua.data_connections where" in sql:
        return "connection_registry"
    if sql.startswith(("select id::bigint as objectid,", "select all id::bigint as objectid,")) and "bench_points" in sql:
        return "features"
    if sql.startswith("select generation from honua.configuration_generation where"):
        return "config_generation"
    return None


def sql_window(path):
    result = {group: {"calls": 0, "plans": 0, "rows": 0, "plan_ms": 0.0, "exec_ms": 0.0} for group in GROUPS}
    with path.open() as source:
        for row in csv.DictReader(source):
            group = classify(row["query"])
            if group is None:
                continue
            item = result[group]
            for key in ("calls", "plans", "rows"):
                item[key] += int(row[key])
            item["plan_ms"] += float(row["total_plan_time"])
            item["exec_ms"] += float(row["total_exec_time"])
    return result


def summarize(raw):
    windows = {}
    for label in LABELS:
        windows[label] = sql_window(raw / (label + ".csv"))
    summary = {}
    for key in ("equality", "prefix", "bbox"):
        labels = [key + "1", key + "2"]
        all_requests = []
        for label in labels:
            entries = json.loads((raw / (label + ".json")).read_text())
            if windows[label]["features"]["calls"] != len(entries):
                raise ValueError(f"{label}: expected one recognized feature SELECT per page. Inspect the raw SQL.")
            all_requests.extend(entries)
        samples = [entry["ms"] for entry in all_requests if entry["reuse"]]
        totals = {}
        for name, groups in (("policy_registry", GROUPS[:4]), ("features", ("features",))):
            total = sum(windows[label][g]["plan_ms"] + windows[label][g]["exec_ms"] for label in labels for g in groups)
            totals[name + "_ms_per_page"] = round(total / len(all_requests), 4)
        summary[key] = {
            "requests": len(all_requests),
            "timed": len(samples),
            "median_http_ms": round(statistics.median(samples), 3),
            "p95_http_ms": round(statistics.quantiles(samples, n=100, method="inclusive")[94], 3),
            **totals,
        }
    for window in windows.values():
        for stats in window.values():
            for name in ("plan_ms", "exec_ms"):
                stats[name] = round(stats[name], 6)
    return {"summary": summary, "sql_windows": windows}


if __name__ == "__main__":
    print(json.dumps(summarize(Path(sys.argv[1])), indent=2))
