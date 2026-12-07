#!/usr/bin/env python3
"""Replay a cumulative public raster row with complete result, WKB and staged TIFF controls."""

import argparse
import gzip
import hashlib
import json
import re
import signal
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from urllib.request import urlopen

from experiment import WCS_PARAMETER_TYPES, scan_log, sql

PRODUCTS = ("wcs/native256", "cog-export/native256", "cog-export/hd512")
REVISION = "e13ab22dfe821bf6a01a80961cd8fbd249e09e7e"
FINAL_SOURCE = "FROM (SELECT rast FROM transformed OFFSET 0) AS export_result"
SQL_TYPES = f"({WCS_PARAMETER_TYPES})"
VARIANTS = ("full_tiff", "full_wkb", "stage_tiff", "stage_wkb", "source_wkb", "frame_wkb")
OPTIONS = "ANALYZE, BUFFERS, FORMAT JSON"
ROOT = Path(__file__).resolve().parents[4]


def write_gz(path, data):
    text = json.dumps(data, sort_keys=True, separators=(",", ":"))
    path.write_bytes(gzip.compress(text.encode(), mtime=0))


def run(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT).strip()


def inventory(container):
    obj = json.loads(run("docker", "inspect", container))[0]
    return {"image_id": obj["Image"], "image_reference": obj["Config"]["Image"],
            "revision": next((item.split("=", 1)[1] for item in obj["Config"]["Env"]
                              if item.startswith("HONUA_GIT_SHA=")), None),
            "cpu_nanocpus": obj["HostConfig"]["NanoCpus"], "memory_bytes": obj["HostConfig"]["Memory"]}


def capture(args, previous):
    setting = "log_min_duration_statement"
    get_setting = f"SELECT setting FROM pg_file_settings WHERE name='{setting}' AND applied AND sourcefile LIKE '%postgresql.auto.conf';"
    original = sql(args.db, get_setting)
    effective = sql(args.db, f"SHOW {setting};")
    captures = {}
    try:
        sql(args.db, f"ALTER SYSTEM SET {setting} = 0; SELECT pg_reload_conf();")
        for _ in range(20):
            if sql(args.db, f"SHOW {setting};") == "0":
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Duration logging did not become effective")
        for product in PRODUCTS:
            oracle = previous[product]["arms"]["honua"]
            since = datetime.now(UTC).isoformat()
            with urlopen(args.base.rstrip("/") + oracle["route"], timeout=60) as res:
                data = res.read()
                if res.status != 200 or res.headers.get_content_type() != "image/tiff":
                    raise ValueError(f"{product} response failed")
            sha = hashlib.sha256(data).hexdigest()
            if sha != oracle["sha256"] or len(data) != oracle["bytes"] or oracle["source_window_status"] != "verified":
                raise ValueError(f"{product} public TIFF changed")
            for _ in range(15):
                log = run("docker", "logs", "--since", since, args.db)
                try:
                    captured = scan_log(log)
                    break
                except ValueError:
                    time.sleep(0.1)
            else:
                raise RuntimeError(f"Missing bound SQL for {product}")
            durations = re.findall(r"duration:\s*([\d.]+) ms\s+execute ([^\n]*?):\s*WITH frame_source AS", log)
            if len(durations) != 1:
                raise ValueError(f"Expected exactly one public raster SQL statement for {product}")
            captured.update(route=oracle["route"], http_sha256=sha, http_bytes=len(data),
                            source_sha256=oracle["source_sha256"], logged_row_ms=float(durations[0][0]),
                            logged_portal=durations[0][1])
            captures[product] = captured
    finally:
        restore = f"SET {setting}='{original}'" if original else f"RESET {setting}"
        sql(args.db, f"ALTER SYSTEM {restore}; SELECT pg_reload_conf();")
        for _ in range(20):
            if sql(args.db, f"SHOW {setting};") == effective and sql(args.db, get_setting) == original:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Could not verify restoration of dedicated DB log setting")
    return captures, {"setting": setting, "effective_before_after": effective, "auto_conf_before_after": original}


def split_queries(query):
    head, marker, tail = query.rpartition("\nSELECT ST_AsGDALRaster(")
    if not marker or not tail.endswith(FINAL_SOURCE):
        raise ValueError("Unexpected raster row projection")
    final = marker.strip() + tail
    binary, replacements = re.subn(r"^SELECT ST_AsGDALRaster\(rast, [^\n]+?\) AS data,",
                                   "SELECT ST_AsBinary(rast) AS data,", final)
    if replacements != 1:
        raise ValueError("Could not isolate encoder")
    source, marker, rest = head.partition("),\nframe_bounds AS (")
    if not marker:
        raise ValueError("Could not isolate source window")
    source_boundary = "FROM (SELECT rast FROM frame_source OFFSET 0) AS export_result"
    staged = "FROM pg_temp.raster_stage"
    stored_source = "WITH frame_source AS (SELECT rast FROM pg_temp.raster_source_stage"
    return {
        "full_tiff": query, "full_wkb": head + "\n" + binary,
        "stage_tiff": final.replace(FINAL_SOURCE, staged), "stage_wkb": binary.replace(FINAL_SOURCE, staged),
        "source_wkb": source + ")\n" + binary.replace(FINAL_SOURCE, source_boundary),
        "frame_wkb": stored_source + marker + rest + "\n" + binary,
    }, {"raster_stage": head + "\nSELECT rast " + FINAL_SOURCE,
        "raster_source_stage": source + ")\nSELECT rast FROM frame_source"}


def call(variant, binds):
    return variant if variant.startswith("stage_") else f"{variant}({binds})"


def replay(db, captured):
    queries, assembly = split_queries(captured["query"])
    binds = ", ".join(captured["parameters"])
    statements = []
    def output(label, stmt):
        statements.extend([f"\\echo @@{label}", stmt + ";"])

    statements.extend(["BEGIN;", "SET LOCAL statement_timeout='30s';", "SET LOCAL plan_cache_mode=force_custom_plan;"])
    for stage, select in assembly.items():
        statements.extend([f"CREATE TEMP TABLE {stage} (rast raster NOT NULL) ON COMMIT DROP;",
                           f"ALTER TABLE {stage} ALTER COLUMN rast SET STORAGE EXTERNAL;",
                           f"PREPARE materialize_{stage}{SQL_TYPES} AS INSERT INTO {stage} {select};",
                           f"EXECUTE materialize_{stage}({binds});", f"ANALYZE {stage};"])
    output("env", """SELECT json_build_object('server',version(),'postgis',postgis_full_version(),
          'postgis_raster',postgis_raster_lib_version(),'gdal',postgis_gdal_version(),
          'jit',current_setting('jit'),'jit_above_cost',current_setting('jit_above_cost'),
          'jit_inline_above_cost',current_setting('jit_inline_above_cost'),
          'jit_optimize_above_cost',current_setting('jit_optimize_above_cost'),
          'work_mem',current_setting('work_mem'),'plan_cache_mode',current_setting('plan_cache_mode'),
          'backend_pid',pg_backend_pid(),'stored_rows',(SELECT count(*) FROM raster_stage),
          'source_rows',(SELECT count(*) FROM raster_source_stage))""")
    for name, query in queries.items():
        types = "" if name.startswith("stage_") else SQL_TYPES
        statements.append(f"PREPARE {name}{types} AS {query};")
        statements.append(f"""PREPARE sig_{name}{types} AS SELECT row_to_json(s) FROM
          (SELECT encode(sha256(data),'hex') AS sha256,octet_length(data) AS bytes,
           width,height,srid,band_count,xmin,ymin,xmax,ymax FROM ({query}) AS row_result OFFSET 0) s;""")
        output("sig/" + name, "EXECUTE sig_" + call(name, binds))
    for mode, repetitions in (("default", 12), ("off", 6)):
        if mode == "off":
            statements.append("SET LOCAL jit=off;")
        for rep in range(-1, repetitions):
            # Rotate each arm into each order position; reverse the second complete cycle.
            offset = rep % len(VARIANTS)
            order = VARIANTS[offset:] + VARIANTS[:offset]
            if rep >= len(VARIANTS):
                order = order[::-1]
            for pos, name in enumerate(order):
                output(f"plan/{mode}/{rep}/{pos}/{name}", f"EXPLAIN ({OPTIONS}, TIMING OFF) EXECUTE {call(name, binds)}")
    statements.append("SET LOCAL jit=DEFAULT;")
    output("timed", f"EXPLAIN ({OPTIONS}, TIMING ON) EXECUTE full_tiff({binds})")
    statements.append("SET LOCAL plan_cache_mode=force_generic_plan;")
    output("generic", f"EXPLAIN ({OPTIONS}, TIMING ON) EXECUTE full_tiff({binds})")
    statements.append("ROLLBACK;")
    raw = sql(db, "\n".join(statements))
    sections = re.split(r"^@@(.+)$", raw, flags=re.MULTILINE)
    results = {label: json.loads(value) for label, value in zip(sections[1::2], sections[2::2], strict=True)}
    sig = {key: results["sig/" + key] for key in VARIANTS}
    metadata = ("width", "height", "srid", "band_count", "xmin", "ymin", "xmax", "ymax")
    if (sig["full_tiff"] != sig["stage_tiff"] or sig["full_wkb"] != sig["stage_wkb"]
            or sig["frame_wkb"] != sig["full_wkb"] or sig["full_tiff"]["sha256"] != captured["http_sha256"]
            or any(sig["full_tiff"][key] != sig["full_wkb"][key] for key in metadata)
            or results["env"]["stored_rows"] != 1 or results["env"]["source_rows"] != 1):
        raise ValueError("Staged row or public TIFF failed equivalence")
    return results, queries


def describe(values):
    return {"median": round(median(values), 3), "min": min(values), "max": max(values), "n": len(values)}


def summarize(results):
    pairs = (("full_tiff", "full_wkb"), ("stage_tiff", "stage_wkb"), ("full_wkb", "frame_wkb"),
             ("frame_wkb", "stage_wkb"), ("full_tiff", "stage_tiff"))
    summary = {}
    for mode in ("default", "off"):
        samples = {name: {} for name in VARIANTS}
        for key, value in results.items():
            if key.startswith(f"plan/{mode}/"):
                _, _, rep, _, name = key.split("/")
                if int(rep) >= 0:
                    samples[name][int(rep)] = value[0]
        summary[mode] = {
            "execution_ms": {name: describe([row["Execution Time"] for row in rows.values()])
                             for name, rows in samples.items()},
            "paired_differences_ms": {
                f"{a}_minus_{b}": describe([round(row["Execution Time"] - samples[b][rep]["Execution Time"], 3)
                                             for rep, row in samples[a].items()]) for a, b in pairs},
            "jit_functions": {name: sorted({row.get("JIT", {}).get("Functions", 0) for row in rows.values()})
                              for name, rows in samples.items()},
        }
    return summary


def terminate(_signum, _frame):
    raise SystemExit("Capture interrupted")


def main():
    signal.signal(signal.SIGTERM, terminate)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--oracles", type=Path, default=ROOT / "docs/evidence/raster-cumulative-20261206/oracles.json",
                        help="oracles.json from the cumulative raster evidence")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    servers = {"honua": inventory(args.server), "db": inventory(args.db)}
    if servers["honua"]["revision"] != REVISION:
        raise ValueError("Unexpected cumulative revision")
    original = json.loads(args.oracles.read_text())
    started = datetime.now(UTC).isoformat()
    start = time.monotonic()
    captures, settings = capture(args, original)
    write_gz(args.output / "public-sql.json.gz", captures)
    groups, recorded = {}, {}
    for product, item in captures.items():
        key = hashlib.sha256(json.dumps([item["query"], item["parameters"]]).encode()).hexdigest()
        groups[product] = key
        if key not in recorded:
            plans, variants = replay(args.db, item)
            recorded[key] = {"variants": variants, "results": plans, "representative": product}
        if recorded[key]["results"]["sig/full_tiff"]["sha256"] != item["http_sha256"]:
            raise ValueError("Merged groups have different payloads")
        print(f"{product} verified", flush=True)
    write_gz(args.output / "replays.json.gz", recorded)
    result = {"server_revision": REVISION, "fixture": servers, "logging_restoration": settings,
              "started_utc": started, "completed_utc": datetime.now(UTC).isoformat(),
              "wall_seconds": round(time.monotonic() - start, 3), "group_by_product": groups,
              "summaries": {key: summarize(data["results"]) for key, data in recorded.items()}}
    (args.output / "run.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
