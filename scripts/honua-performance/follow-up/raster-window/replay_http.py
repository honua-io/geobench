#!/usr/bin/env python3
"""Compare two WCS servers using a fixed schedule of GetCoverage requests."""
import argparse
import concurrent.futures
import hashlib
import http.client
import json
import math
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from urllib.parse import urlsplit

from experiment import SHAPES, discover, sql, url, write_json


def measure(base, paths, hashes, clients, cycles):
    target = urlsplit(base)
    shapes = list(paths)
    barrier = Barrier(clients + 1)

    def worker(client):
        conn = http.client.HTTPConnection(target.hostname, target.port, timeout=180)
        rows = []
        barrier.wait()
        try:
            for ordinal in range(len(shapes) * cycles):
                shape = shapes[(ordinal + client) % len(shapes)]
                started = time.perf_counter()
                conn.request("GET", paths[shape], headers={"Accept-Encoding": "identity"})
                response = conn.getresponse()
                headers_ms = (time.perf_counter() - started) * 1000
                body = response.read()
                duration = (time.perf_counter() - started) * 1000
                mime = response.headers.get_content_type()
                sha = hashlib.sha256(body).hexdigest()
                rows.append({"client": client, "ordinal": ordinal, "shape": shape, "ms": duration,
                             "headers_ms": headers_ms, "status": response.status, "mime": mime, "bytes": len(body), "sha256": sha,
                             "passed": response.status == 200 and mime == "image/tiff" and sha == hashes[shape]})
        finally:
            conn.close()
        return rows

    with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as pool:
        futures = [pool.submit(worker, client) for client in range(clients)]
        start = time.perf_counter()
        barrier.wait()
        rows = [row for future in futures for row in future.result()]
        return rows, time.perf_counter() - start


def summarize(rows):
    durations = sorted(row["ms"] for row in rows)
    return {"n": len(rows), "errors": sum(not r["passed"] for r in rows), "median_ms": statistics.median(durations),
            "p95_nearest_rank_ms": durations[math.ceil(.95 * len(rows)) - 1]}


def sql_snapshot(db, stage="export"):
    fields = ("calls", "plans", "rows", "total_exec_time", "total_plan_time", "shared_blks_hit",
              "shared_blks_read", "shared_blks_dirtied", "shared_blks_written", "temp_blks_read",
              "temp_blks_written", "shared_blk_read_time", "shared_blk_write_time", "temp_blk_read_time",
              "temp_blk_write_time")
    # pg_stat_statements retains the first representative text for a query ID. Any
    # PREPARE used in the independent SQL controls can supply that text.
    representative = "regexp_replace(query, '^PREPARE [a-z0-9_]+([(][^)]*[)])? AS[[:space:]]+', '', 'i')"
    prefix, marker = {
        "export": ("WITH frame_source AS (", "ST_AsGDALRaster"),
        "primary_info": ("SELECT id, layer_id, name, width, height, band_count, pixel_type, srid,", " AS uniform_nodata,"),
        "selection": ("WITH candidate AS (", " AS uniform_nodata,"),
    }[stage]
    selector = f"{representative} LIKE '{prefix}%' AND query LIKE '%{marker}%'"
    statement = (f"SELECT row_to_json(t) FROM (SELECT queryid::text, {', '.join(fields)} "
                 f"FROM pg_stat_statements WHERE {selector}) t")
    return {row.pop("queryid"): row for row in
            (json.loads(line) for line in sql(db, statement).splitlines())}


def table_snapshot(db):
    statement = """SELECT row_to_json(t) FROM (
        SELECT relname, heap_blks_read, heap_blks_hit, idx_blks_read, idx_blks_hit,
               toast_blks_read, toast_blks_hit, tidx_blks_read, tidx_blks_hit
        FROM pg_statio_user_tables
        WHERE schemaname='honua' AND relname IN ('raster_data','raster_blocks')
    ) t"""
    return {row.pop("relname"): row for row in
            (json.loads(line) for line in sql(db, statement).splitlines())}


def delta(before, after):
    result = {}
    for key, counters in after.items():
        delta = {field: value - before.get(key, {}).get(field, 0) for field, value in counters.items()}
        if any(delta.values()):
            result[key] = delta
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--db", required=True, help="dedicated DB with pg_stat_statements loaded")
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--shapes", nargs="+", choices=tuple(SHAPES), default=["small", "medium", "large", "aligned", "padded"])
    p.add_argument("--clients", type=int, default=2)
    p.add_argument("--cycles", type=int, default=8)
    p.add_argument("--pairs", type=int, default=3)
    args = p.parse_args()
    if min(args.clients, args.cycles, args.pairs) < 1:
        p.error("clients, cycles and pairs must be positive")
    if len(set(args.shapes)) != len(args.shapes):
        p.error("each shape must be unique")
    args.output.mkdir(parents=True, exist_ok=True)
    hashes = {s: hashlib.sha256((args.capture / f"{s}.tif").read_bytes()).hexdigest() for s in args.shapes}

    def get_paths(base):
        coverage = discover(base)
        return {shape: url(base, shape, coverage).removeprefix(base) for shape in args.shapes}

    run_pairs(args, get_paths, hashes, ("export", "primary_info"))


def run_pairs(args, get_paths, hashes, stages):
    for rep in range(args.pairs):
        arms = ["baseline", "candidate"] if rep % 2 == 0 else ["candidate", "baseline"]
        for arm in arms:
            out = args.output / f"pair{rep + 1}-{arm}.json"
            if out.exists():
                raise FileExistsError(out)
            base = getattr(args, arm).rstrip("/")
            paths = get_paths(base)
            warm, _ = measure(base, paths, hashes, args.clients, 1)
            if any(not r["passed"] for r in warm):
                raise ValueError(f"{arm} failed warmup: {json.dumps([r for r in warm if not r['passed']])}")
            time.sleep(1.1)  # Allow idle pooled PostgreSQL backends to flush relation statistics.
            tables_before = table_snapshot(args.db)
            before = {stage: sql_snapshot(args.db, stage) for stage in stages}
            started = datetime.now(UTC).isoformat()
            rows, elapsed = measure(base, paths, hashes, args.clients, args.cycles)
            windows = {f"{stage}_sql_window": delta(before[stage], sql_snapshot(args.db, stage)) for stage in stages}
            time.sleep(1.1)
            tables = delta(tables_before, table_snapshot(args.db))
            summary = summarize(rows)
            write_json(out, {"arm": arm, "pair": rep + 1, "utc_start": started, "clients": args.clients,
                             "elapsed_s": elapsed, "rps": len(rows) / elapsed, "shapes": args.shapes,
                             "warmup": summarize(warm), "summary": summary, "rows": rows, **windows, "raster_table_window": tables,
                             "by_shape": {s: summarize([r for r in rows if r["shape"] == s]) for s in args.shapes}})
            print(out, summary, flush=True)
            if sum(row["calls"] for row in windows[f"{stages[0]}_sql_window"].values()) != len(rows):
                raise ValueError("measured SQL count differs from the number of HTTP responses")
            if summary["errors"]:
                raise ValueError("response oracle failed")


if __name__ == "__main__":
    main()
