"""Capture cumulative PostgreSQL counters around one diagnostic raster workload."""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

LOCAL_WINDOW = "whole k6 process including warmup and drain"
REMOTE_WINDOW = "isolated raster suite including the route probe, warmup and drain"

SQL = """
SELECT json_build_object(
    'at', clock_timestamp(), 'postmaster', pg_postmaster_start_time(),
    'db_oid', datid, 'reset', stats_reset, 'block_size', current_setting('block_size')::int,
    'tracking', current_setting('track_counts')::boolean,
    'database', json_build_object('blocks_read', blks_read, 'blocks_hit', blks_hit,
                                  'temp_files', temp_files, 'temp_bytes', temp_bytes),
    'tables', COALESCE((
        SELECT json_object_agg(relid, json_build_object(
            'name', format('%I.%I', schemaname, relname),
            'heap_read', coalesce(heap_blks_read, 0), 'heap_hit', coalesce(heap_blks_hit, 0),
            'index_read', coalesce(idx_blks_read, 0), 'index_hit', coalesce(idx_blks_hit, 0),
            'toast_read', coalesce(toast_blks_read, 0), 'toast_hit', coalesce(toast_blks_hit, 0),
            'toast_index_read', coalesce(tidx_blks_read, 0), 'toast_index_hit', coalesce(tidx_blks_hit, 0)))
        FROM pg_statio_user_tables), '{}'::json))
FROM pg_stat_database WHERE datname = current_database()
"""


def snapshot(server):
    command = ["docker", "compose", "--profile", server, "exec", "-T", "postgis-" + server,
               "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "geobench", "-d", "geobench", "-c", SQL]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=15)
        return {"sample": json.loads(result.stdout)}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {"error": type(error).__name__}


def counter_delta(before, after):
    if before.keys() != after.keys() or any(after[key] < value for key, value in before.items()):
        return None
    return {key: after[key] - value for key, value in before.items()}


def summarize(start, end):
    if "sample" not in start or "sample" not in end:
        return {"status": "unavailable", "reason": "missing snapshot"}
    a, b = start["sample"], end["sample"]
    if not a["tracking"] or not b["tracking"]:
        return {"status": "unavailable", "reason": "track_counts disabled"}
    if any(a[key] != b[key] for key in ("postmaster", "db_oid", "reset", "block_size")):
        return {"status": "unavailable", "reason": "database restarted, replaced or reset"}
    database = counter_delta(a["database"], b["database"])
    if database is None:
        return {"status": "unavailable", "reason": "database counters decreased"}
    output = {"status": "available", "from": a["at"], "to": b["at"],
              "block_size": b["block_size"], "database": database}
    tables = {}
    if a["tables"].keys() == b["tables"].keys():
        for oid, before in a["tables"].items():
            after = b["tables"][oid]
            if before["name"] != after["name"]:
                break
            delta = counter_delta({k: v for k, v in before.items() if k != "name"},
                                  {k: v for k, v in after.items() if k != "name"})
            if delta is None:
                break
            if any(delta.values()):
                tables[before["name"]] = delta
        else:
            output["changed_tables"] = tables
            return output
    output["tables_unavailable"] = "relation changed or counters decreased"
    return output


def capture(phase, server, path):
    if phase == "start":
        window = REMOTE_WINDOW if os.environ.get("GEOBENCH_RASTER_GENERATOR_HOST") else LOCAL_WINDOW
        data = {"window": window, "start": snapshot(server),
                "summary": {"status": "pending"}}
    else:
        # Idle backends may flush statistics up to a second after the last operation.
        time.sleep(1.1)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {"start": {"error": "missing start artifact"}}
        data["end"] = snapshot(server)
        data["summary"] = summarize(data["start"], data["end"])
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["start", "finish"])
    parser.add_argument("server", choices=["honua", "geoserver"])
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    capture(args.phase, args.server, args.path)
