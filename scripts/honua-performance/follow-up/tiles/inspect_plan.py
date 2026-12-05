#!/usr/bin/env python3
"""Emit independently timed EXPLAIN statements or compact their raw plans."""
import argparse
import json
import runpy
import sys
from collections import Counter
from pathlib import Path

import probe


def compact(roots):
    root, = roots
    plan = root["Plan"]
    loops = {}
    def visit(node):
        name = node.get("Subplan Name", "")
        if name.startswith("CTE p") and name[5:].isdigit():
            loops[name] = node["Actual Loops"]
        for child in node.get("Plans", []):
            visit(child)
    visit(plan)
    return {"execution_ms": root["Execution Time"], "temp_read_blocks": plan.get("Temp Read Blocks", 0),
            "temp_written_blocks": plan.get("Temp Written Blocks", 0), "mvt_cte_loops": loops}


def decode(data):
    decoder = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tiles-outbox/http-tiles.py"))
    identifiers, vertices, keys = decoder["decode"](data)
    fields = decoder["fields"]
    layer, = [value for field, value in fields(data) if field == 3]
    kinds = Counter(dict(fields(value))[3] for field, value in fields(layer) if field == 2)
    kind = {"line": 2, "polygon": 3}[probe.SHAPE]
    if identifiers != list(range(1, 1001)) or kinds != {kind: 1000}:
        raise ValueError("Unexpected feature IDs, ordering or geometry types")
    return {"features": len(identifiers), "ordered_ids": "1..1000", "vertices_excluding_closepath": vertices,
            "geometry_type": probe.SHAPE, "keys": keys}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["compact", "decode", *probe.FIRST_SHARED_STEP])
    parser.add_argument("value", type=int, nargs="?")
    args = parser.parse_args()
    if args.action == "compact":
        print(json.dumps(compact(json.load(sys.stdin)), separators=(",", ":")))
    elif args.action == "decode":
        print(json.dumps(decode(bytes.fromhex(sys.stdin.read().strip()))))
    else:
        query = (probe.current_pass(args.value) if args.action == "current" else
                 probe.shared_statement(probe.FIRST_SHARED_STEP[args.action]).replace("budget", str(args.value)))
        print("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + query + ";")
