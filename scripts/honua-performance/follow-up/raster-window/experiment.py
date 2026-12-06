#!/usr/bin/env python3
"""Capture and replay the prepared raster export query from a dedicated benchmark database."""
import argparse
import hashlib
import json
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from xml.etree import ElementTree

SHAPES = {
    "small": (139.2325, 35.2325, 139.3325, 35.3325),
    "medium": (136.7825, 32.7825, 141.7825, 37.7825),
    "large": (124.2825, 20.2825, 154.2825, 50.2825),
    "aligned": (-20, 20, -7.2, 32.8),
    "padded": (-12, 88, -8, 92),
    "projected": (136.7825, 32.7825, 141.7825, 37.7825),
}
WCS_PARAMETER_TYPES = "bytea, integer, integer, bigint, integer, integer, integer"
VARIANTS = ("baseline", "window-once", "frame-once", "both-once")


def sql(db, statement):
    proc = subprocess.run(["docker", "exec", "-i", db, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                           "-U", "geobench", "-d", "geobench"], input=statement, text=True, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(proc.stderr)
    return proc.stdout.strip()


def discover(base):
    endpoint = f"{base.rstrip('/')}/ogc/services/default/wcs"
    with urlopen(endpoint + "?SERVICE=WCS&VERSION=1.0.0&REQUEST=GetCapabilities", timeout=30) as response:
        document = ElementTree.fromstring(response.read())
    names = [node.text for node in document.findall(".//{*}CoverageOfferingBrief/{*}name")]
    if len(names) != 1 or not names[0]:
        raise ValueError(f"expected one WCS coverage, found {names}")
    return names[0]


def url(base, shape, coverage):
    query = {"SERVICE": "WCS", "VERSION": "1.0.0", "REQUEST": "GetCoverage", "COVERAGE": coverage,
             "CRS": "EPSG:4326", "BBOX": ",".join(map(str, SHAPES[shape])), "WIDTH": 256, "HEIGHT": 256,
             "FORMAT": "image/tiff"}
    if shape == "projected":
        query["RESPONSE_CRS"] = "EPSG:3857"
    return f"{base.rstrip('/')}/ogc/services/default/wcs?{urlencode(query)}"


def request(base, shape, coverage):
    with urlopen(url(base, shape, coverage), timeout=150) as response:
        body = response.read()
        if response.status != 200 or response.headers.get_content_type() != "image/tiff":
            raise ValueError(f"{shape}: HTTP {response.status}, {response.headers.get_content_type()}, {body[:300]!r}")
    return body


def scan_log(log, *, opening="WITH frame_source AS ("):
    match = re.search(r"LOG:\s+duration:[^\n]*?execute [^\n]+?:\s*(" + re.escape(opening) + r".+?)\s*\n"
                      r"[^\n]*?DETAIL:\s+[Pp]arameters:\s*([^\n]+)", log, re.DOTALL)
    if not match:
        raise ValueError(f"No query beginning with {opening!r} and bound parameters in PostgreSQL log")
    query = "\n".join(line.lstrip("\t") for line in match[1].splitlines())
    pairs = re.findall(r"\$(\d+) = ('(?:[^']|'')*'|NULL)(?:, |$)", match[2])
    params = {int(key): value for key, value in pairs}
    if set(params) != {int(key) for key in re.findall(r"\$(\d+)", query)}:
        raise ValueError("Incomplete PostgreSQL parameter record")
    return {"query": query, "parameters": [params[i] for i in range(1, len(params) + 1)]}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


@contextmanager
def statement_logging(db):
    # This is a disposable, dedicated database. Restore its previous setting.
    state = sql(db, """SELECT setting FROM pg_file_settings
                WHERE name='log_min_duration_statement' AND sourcefile LIKE '%postgresql.auto.conf' AND applied;""")
    sql(db, "ALTER SYSTEM SET log_min_duration_statement = 0; SELECT pg_reload_conf();")
    try:
        time.sleep(0.4)
        yield
    finally:
        restore = f"SET log_min_duration_statement = '{state}'" if state else "RESET log_min_duration_statement"
        sql(db, f"ALTER SYSTEM {restore}; SELECT pg_reload_conf();")


def logged_query(db, start, opening="WITH frame_source AS ("):
    for _ in range(10):
        time.sleep(0.15)
        logs = subprocess.run(["docker", "logs", "--since", start, db], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, check=True).stdout
        try:
            return scan_log(logs, opening=opening)
        except ValueError:
            continue
    raise ValueError(f"No complete {opening!r} SQL capture since {start}")


def capture(args):
    coverage = discover(args.base)
    print(f"WCS coverage {coverage}", flush=True)
    with statement_logging(args.db):
        for shape in args.shapes:
            start = datetime.now(UTC).isoformat()
            body = request(args.base, shape, coverage)
            (args.output / f"{shape}.tif").write_bytes(body)
            write_json(args.output / f"{shape}.json", logged_query(args.db, start))
            print(f"{shape}: {len(body)} bytes", flush=True)


def alter(query, variant):
    if variant in ("window-once", "both-once"):
        token = " AS pixels) AS export_source"
        if query.count(token) != 1:
            raise ValueError("Unexpected lateral projection")
        query = query.replace(token, " AS pixels OFFSET 0) AS export_source")
    if variant in ("frame-once", "both-once"):
        if not query.endswith("FROM transformed"):
            raise ValueError("Unexpected result projection")
        query = query.removesuffix("FROM transformed") + "FROM (SELECT rast FROM transformed OFFSET 0) AS export_result"
    return query


def walk(node):
    yield node
    for child in node.get("Plans", []):
        yield from walk(child)


def plans(args):
    results = []
    for shape in args.shapes:
        item = json.loads((args.output / f"{shape}.json").read_text())
        values = ", ".join(item["parameters"])
        signatures = {}
        for variant in VARIANTS:
            query = alter(item["query"], variant)
            digest = sql(args.db, f"PREPARE verify({WCS_PARAMETER_TYPES}) AS "
                         "SELECT row_to_json(t) FROM (SELECT md5(data), width, height, srid, band_count, "
                         f"xmin, ymin, xmax, ymax FROM ({query}) as raster_export) t;\nEXECUTE verify({values});")
            signatures[variant] = json.loads(digest)
        write_json(args.output / f"signatures-{shape}.json", signatures)
        if any(value != signatures["baseline"] for value in signatures.values()):
            raise ValueError(f"{shape}: variant output mismatch")
        for rep in range(args.repetitions + 1):
            order = VARIANTS[rep % 4:] + VARIANTS[:rep % 4]
            for variant in order:
                query = alter(item["query"], variant)
                prefix = f"PREPARE render({WCS_PARAMETER_TYPES}) AS " + query + ";\n"
                plan = json.loads(sql(args.db, prefix +
                                      f"EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON,TIMING OFF) EXECUTE render({values});"))[0]
                root = plan["Plan"]
                nodes = list(walk(root))
                blocks = [n for n in nodes if n.get("Relation Name") == "raster_blocks"]
                frames = [n for n in nodes if n.get("Subplan Name") == "CTE frame_input"]
                fallback = [n for n in nodes if n.get("Subplan Name") == "CTE frame_clipped"]
                results.append({"shape": shape, "variant": variant, "repetition": rep, "warmup": rep == 0,
                                "plan_ms": plan["Planning Time"], "execution_ms": plan["Execution Time"],
                                "jit_functions": plan.get("JIT", {}).get("Functions", 0),
                                "jit_options": plan.get("JIT", {}).get("Options", {}),
                                "root_cost": root["Total Cost"],
                                "shared_hit_blocks": root["Shared Hit Blocks"], "shared_read_blocks": root["Shared Read Blocks"],
                                "temp_read_blocks": root["Temp Read Blocks"], "temp_written_blocks": root["Temp Written Blocks"],
                                "native_blocks_readers": len(blocks), "native_blocks_loops": sum(n["Actual Loops"] for n in blocks),
                                "native_blocks_rows": sum(n["Actual Rows"] * n["Actual Loops"] for n in blocks),
                                "frame_loops": sum(n["Actual Loops"] for n in frames),
                                "canvas_clip_loops": sum(n["Actual Loops"] for n in fallback),
                                "query_sha256": hashlib.sha256(query.encode()).hexdigest()})
                write_json(args.output / "plans.json", results)
                if rep == 0:
                    write_json(args.output / f"plan-{shape}-{variant}.json", plan)
        print(shape, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("capture", "plans"))
    parser.add_argument("--db", required=True, help="name of dedicated PostgreSQL container")
    parser.add_argument("--base", default="http://localhost:38681")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--shapes", nargs="+", choices=tuple(SHAPES), default=tuple(SHAPES))
    parser.add_argument("--repetitions", type=int, default=3)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    {"capture": capture, "plans": plans}[args.mode](args)


if __name__ == "__main__":
    main()
