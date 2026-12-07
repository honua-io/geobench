"""Record isolated PostgreSQL 17 statement counters around a bbox workload."""

import argparse
import csv
import io
import json
import subprocess
from collections import defaultdict
from pathlib import Path

from summarize import classify

COUNTERS = ("calls", "plans", "rows", "shared_blks_hit", "shared_blks_read",
            "temp_blks_read", "temp_blks_written", "total_plan_time", "total_exec_time")
INFO = """SELECT pg_postmaster_start_time(), stats_reset, dealloc,
                 current_setting('pg_stat_statements.track_planning')
          FROM pg_stat_statements_info"""
STATS = f"""SELECT userid, dbid, toplevel, queryid, stats_since, {', '.join(COUNTERS)}, query
            FROM pg_stat_statements
            WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
              AND query NOT ILIKE '%pg_stat_statements%'"""


def category(query):
    sql = " ".join(query.lower().replace('"', '').split())
    if sql.startswith("select attribute collate") and "from honua.rbac_field_mask_policies " in sql:
        return "combined_masks"
    if ("from public.bench_points" in sql and "count(*) over () as __geobench_matched" in sql
            and "as page_keys using (id)" in sql):
        return "source_key_window"
    legacy = classify(query)
    if legacy:
        return "source_page" if legacy == "features" else legacy
    if "from public.bench_points" in sql and sql.startswith("select "):
        if sql.startswith("select count("):
            return "source_bounded_count" if "gt_limited_" in sql else "source_full_count"
        if "order by" in sql and "limit " in sql:
            return "source_page"
    if sql.startswith(("begin", "commit", "rollback", "set ", "show ", "discard ")):
        return "session"
    return "other"


def fetch(container, sql):
    query = f"COPY ({sql}) TO STDOUT WITH (FORMAT csv, HEADER true)"
    output = subprocess.check_output(
        ["docker", "exec", container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
         "-U", "geobench", "-d", "geobench", "-c", query], text=True)
    return list(csv.DictReader(io.StringIO(output)))


def snapshot(container):
    info, = fetch(container, INFO)
    if info["current_setting"] != "on":
        raise ValueError("Enable pg_stat_statements.track_planning before the workload")
    entries = {}
    for row in fetch(container, STATS):
        key = "/".join(row[k] for k in ("userid", "dbid", "toplevel", "queryid"))
        entries[key] = {
            "group": category(row["query"]), "since": row["stats_since"],
            **{k: float(row[k]) if k.endswith("_time") else int(row[k]) for k in COUNTERS}}
    if fetch(container, INFO) != [info]:
        raise ValueError("Statement counters were reset or evicted during snapshot")
    return {"container": container, "info": info, "entries": entries}


def difference(before, after):
    if (before["container"], before["info"]) != (after["container"], after["info"]):
        raise ValueError("Container, postmaster, reset or eviction changed during window")
    if before["entries"].keys() - after["entries"].keys():
        raise ValueError("A statement disappeared during window")
    totals = defaultdict(lambda: dict.fromkeys(COUNTERS, 0))
    for key, row in after["entries"].items():
        old = before["entries"].get(key, {})
        if old and (old["since"], old["group"]) != (row["since"], row["group"]):
            raise ValueError(f"Statement {key} was replaced")
        delta = {k: row[k] - old.get(k, 0) for k in COUNTERS}
        if min(delta.values()) < 0:
            raise ValueError(f"Counter decreased for {key}")
        if any(delta.values()):
            for k, value in delta.items():
                totals[row["group"]][k] += value
    return dict(totals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    snap = modes.add_parser("snapshot")
    snap.add_argument("container")
    snap.add_argument("output", type=Path)
    diff = modes.add_parser("diff")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    args = parser.parse_args()
    if args.action == "snapshot":
        result = snapshot(args.container)
        with args.output.open("x") as handle:
            json.dump(result, handle, sort_keys=True)
    else:
        print(json.dumps(difference(json.loads(args.before.read_text()),
                                    json.loads(args.after.read_text())), indent=2, sort_keys=True))
