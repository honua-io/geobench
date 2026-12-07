"""Replay seven source-aligned WCS and ImageServer products across two pinned Honua builds."""

import argparse
import hashlib
import importlib
import json
import platform
import statistics
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

replay = importlib.import_module("replay-raster-products")
sys.path.insert(0, str(Path(__file__).resolve().parent / "honua-performance/follow-up/raster-window"))
pg = importlib.import_module("replay_http")
PRODUCTS = ("wcs/medium", "wcs/native256", "wcs/source16", "wcs/source384",
            "cog-export/medium", "cog-export/hd512", "cog-export/native256")
ARMS = ("baseline", "candidate")
PINS = {
    "baseline": ("9de7bd1a24873eeebe93ccb8c6f1ba1a4fb9ddaa",
                 "sha256:b2e6576240c1adce6abef25173de4edf5215bf0ec6c3ce186ec30a9f99969019"),
    "candidate": ("e13ab22dfe821bf6a01a80961cd8fbd249e09e7e",
                  "sha256:2368dcf90c95dd75207e947b798b8933f082c0d0e8d666b18e7cd4f15d54ce7a"),
}
DB_IMAGE = "sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f"
SOURCE_SHA256 = "24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b"
SQL_COUNTERS = """
WITH normalized AS (
    SELECT *, regexp_replace(query, '^PREPARE [a-z0-9_]+([(][^)]*[)])? AS[[:space:]]+', '', 'i') AS body
    FROM pg_stat_statements
    WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
), stages AS (
    SELECT queryid::text, calls, total_exec_time, shared_blks_hit, shared_blks_read, temp_blks_read,
           temp_blks_written,
           CASE WHEN body LIKE 'WITH frame_source AS (%' AND body LIKE '%ST_AsGDALRaster%' THEN 'export'
                WHEN body LIKE 'SELECT id, layer_id, name, width, height, band_count, pixel_type, srid,%'
                     AND body LIKE '% AS uniform_nodata,%' THEN 'primary_info'
                WHEN body LIKE 'WITH candidate AS (%' AND body LIKE '% AS uniform_nodata,%' THEN 'selection'
           END AS stage
    FROM normalized
)
SELECT row_to_json(stages) FROM stages WHERE stage IS NOT NULL
"""


def snapshot(db):
    # PostgreSQL idle pooled backends may flush their per-relation counters once per second.
    time.sleep(1.1)
    stages = {key: {} for key in ("export", "primary_info", "selection")}
    for line in pg.sql(db, SQL_COUNTERS).splitlines():
        row = json.loads(line)
        stages[row.pop("stage")][row.pop("queryid")] = row
    return {**stages, "tables": pg.table_snapshot(db)}


def resources(args):
    items = {}
    for arm in ARMS:
        current = replay.resource_snapshot({"honua": getattr(args, f"{arm}_container"), "honua-db": args.db})
        items[arm] = current["honua"]
        items["database"] = current["honua-db"]
    return items


def errors_for_resources(items):
    errors = []
    for name, item in items.items():
        if item["state"] != "running" or item["restarts"] or item["oom_killed"]:
            errors.append(f"{name} unavailable, restarted or OOM")
        if (item["cpu_nanos"], item["memory_bytes"]) != (4_000_000_000, 4 * 1024**3):
            errors.append(f"{name} resource budget")
    if items["database"]["image_id"] != DB_IMAGE:
        errors.append("database image")
    for arm, (revision, image) in PINS.items():
        app = items[arm]
        if app["source_revision"] != revision or app["image_id"] != image:
            errors.append(f"{arm} revision or image")
        if app["settings"] != replay.HONUA_SETTINGS:
            errors.append(f"{arm} cache or connection settings")
    return errors


def database_metrics(deltas, product, attempts):
    metadata = "primary_info" if product.startswith("wcs/") else "selection"
    stages = {}
    for stage in ("export", metadata):
        counts = deltas[stage].values()
        calls = sum(row["calls"] for row in counts)
        stages[stage] = {"calls": calls, "exec_ms_per_attempt": sum(row["total_exec_time"] for row in counts) / attempts}
    relation = deltas["tables"].get("raster_data", {})
    return {"stages": stages, "expected_stage_counts": all(row["calls"] == attempts for row in stages.values()),
            "parent_toast_hits_per_attempt": relation.get("toast_blks_hit", 0) / attempts,
            "parent_toast_reads_per_attempt": relation.get("toast_blks_read", 0) / attempts}


def run(args):
    if hashlib.sha256(args.source.read_bytes()).hexdigest() != SOURCE_SHA256:
        raise ValueError("Input GeoTIFF differs from the qualified matrix source")
    args.output.mkdir(parents=True, exist_ok=False)
    before = resources(args)
    if errors := errors_for_resources(before):
        raise ValueError(errors)
    start = datetime.now(UTC).isoformat()
    proofs = replay.audit(args, arm_servers=dict.fromkeys(ARMS, "honua"), products=PRODUCTS)
    replay.write_json(args.output / "oracles.json", proofs)
    print("Initial oracles:", {p: o["verdict"] for p, o in proofs.items()}, flush=True)
    blocks = []
    for repeat, clients, product, arm in replay.order(args.repeats, products=PRODUCTS, arms=ARMS):
        if proofs[product]["verdict"] != "Comparable":
            continue
        labels = {"repeat": repeat, "clients": clients, "product": product, "arm": arm}
        proof = proofs[product]["arms"][arm]
        prior = {}
        rows = replay.block(getattr(args, arm), proof["route"], clients, args.attempts, args.warm_per_client,
                            before_measure=lambda prior=prior: prior.update(snapshot(args.db)))
        after = snapshot(args.db)
        deltas = {key: pg.delta(prior[key], current) for key, current in after.items()}
        replay.validate(rows, proof)
        block = {**labels, **replay.block_metrics(rows), "pg_deltas": deltas,
                 "database": database_metrics(deltas, product, args.attempts)}
        passed = [r for r in rows if r["phase"] == "measure" and not r["error"]]
        block["body_transfer_p95_ms"] = replay.percentile([(r["total_ns"] - r["headers_ns"]) / 1e6 for r in passed])
        blocks.append(block)
        replay.append_attempts(args.output / "attempts.csv.gz", labels, rows)
        replay.write_json(args.output / "blocks.json", blocks)
        print(len(blocks), repeat, clients, product, arm, block["passed"], block["database"]["stages"], flush=True)
    final = resources(args)
    errors = errors_for_resources(final)
    if before != final:
        errors.append("Container lifecycle, resources or identity changed during measurement")
    cells = replay.summarize(blocks, proofs, errors, args.repeats, args.attempts, products=PRODUCTS,
                             arms=("candidate", "baseline"))
    for cell in cells:
        matched = [b for b in blocks if (b["product"], b["clients"]) == (cell["product"], cell["clients"])]
        cell["database_counts_qualified"] = (len(matched) == args.repeats * 2 and
                                             all(b["database"]["expected_stage_counts"] for b in matched))
        for arm in ARMS:
            body_p95 = [b["body_transfer_p95_ms"] for b in matched if b["arm"] == arm and b["body_transfer_p95_ms"] is not None]
            if body_p95:
                cell["arms"][arm]["body_transfer_p95_ms"] = {
                    "min": min(body_p95), "median": statistics.median(body_p95), "max": max(body_p95)}
    summary = {"started_utc": start, "finished_utc": datetime.now(UTC).isoformat(),
               "pins": PINS, "source_sha256": SOURCE_SHA256,
               "harness_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent,
                                                           text=True).strip(),
               "python": platform.python_version(), "machine": platform.machine(), "repeats": args.repeats,
               "attempts_per_block": args.attempts, "warm_per_client": args.warm_per_client,
               "resources_before": before, "resources_after": final, "resource_errors": errors, "cells": cells}
    replay.write_json(args.output / "summary.json", summary)
    return 0 if all(cell["qualified"] and cell["database_counts_qualified"] for cell in cells) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--baseline", default="http://localhost:38684")
    parser.add_argument("--candidate", default="http://localhost:38687")
    parser.add_argument("--baseline-container", default="gb-wcs-export-dec06-primary-single-band")
    parser.add_argument("--candidate-container", default="gb-wcs-export-dec06-raster-combined")
    parser.add_argument("--db", default="gb-wcs-export-dec06-postgis-honua-1")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--attempts", type=int, default=24)
    parser.add_argument("--warm-per-client", type=int, default=2)
    parser.set_defaults(source_sha256=SOURCE_SHA256)
    args = parser.parse_args()
    if args.repeats < 2 or args.attempts < 4 or args.attempts % 4 or args.warm_per_client < 1:
        parser.error("Need two or more pairs, positive warmups, and attempts divisible by four")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
