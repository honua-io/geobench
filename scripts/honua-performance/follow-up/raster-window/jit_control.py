#!/usr/bin/env python3
"""Isolate PostgreSQL JIT cost on two captured WCS export statements using session-local settings."""
import argparse
import json
from pathlib import Path

from experiment import WCS_PARAMETER_TYPES, sql, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", required=True)
    p.add_argument("--candidate-capture", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()

    defaults = {key: sql(args.db, f"SHOW {key}") for key in
                ("jit", "jit_above_cost", "jit_inline_above_cost", "jit_optimize_above_cost")}
    rows = []
    for shape in ("small", "projected"):
        item = json.loads((args.candidate_capture / f"{shape}.json").read_text())
        query = item["query"]
        assert query.count("OFFSET 0") == 2
        values = ", ".join(item["parameters"])
        signatures = {}
        for pair in range(4):
            arms = ("default", "off")
            for setting in (arms if pair % 2 == 0 else reversed(arms)):
                setup = "SET jit = off; " if setting == "off" else ""
                if pair == 0:
                    query_digest = "SELECT row_to_json(t) FROM (SELECT md5(data), width, height, srid, band_count, " \
                                   f"xmin, ymin, xmax, ymax FROM ({query}) x) t"
                    digest = sql(args.db, setup + f"PREPARE p({WCS_PARAMETER_TYPES}) AS {query_digest}; EXECUTE p({values});")
                    signatures[setting] = json.loads(digest)
                prefix = setup + f"PREPARE p({WCS_PARAMETER_TYPES}) AS {query};"
                plan = json.loads(sql(args.db, prefix + f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON, TIMING OFF) EXECUTE p({values});"))[0]
                root = plan["Plan"]
                rows.append({"shape": shape, "setting": setting, "pair": pair, "warmup": pair == 0,
                             "plan_ms": plan["Planning Time"], "execution_ms": plan["Execution Time"],
                             "root_cost": root["Total Cost"], "jit_functions": plan.get("JIT", {}).get("Functions", 0),
                             "shared_hits": root["Shared Hit Blocks"], "shared_reads": root["Shared Read Blocks"],
                             "output": signatures[setting]})
        assert signatures["default"] == signatures["off"]
    write_json(args.output, {"defaults": defaults, "samples": rows})


if __name__ == "__main__":
    main()
