#!/usr/bin/env python3
"""Verify and aggregate the archived all-band canvas SQL study."""
import argparse
import gzip
import json
import statistics
from pathlib import Path

from experiment import SHAPES, write_json


def spread(numbers):
    return {"median": statistics.median(numbers), "min": min(numbers), "max": max(numbers)}


def aggregate(receipt):
    rows = receipt["samples"]
    controls = receipt["semantics"]
    assert len(rows) == 96 and len(controls["per-band"]) == 13 and controls["per-band"] == controls["all-band"]
    assert set(receipt["representative_plans"]) == {f"{s}-{a}" for s in SHAPES for a in ("all-band", "per-band")}
    result = {"semantic_cases": [r["name"] for r in controls["per-band"]], "observations": len(rows), "shapes": {}}
    metrics = ("execution_ms", "planning_ms", "plan_cost", "jit_functions", "sort_actual_rows", "sort_estimated_rows",
               "shared_hits", "shared_reads", "temp_reads", "temp_writes")
    for shape in SHAPES:
        shape_rows = [r for r in rows if r["shape"] == shape]
        assert len(shape_rows) == 16 and all(r["output"] == shape_rows[0]["output"] for r in shape_rows)
        groups = {}
        for mode in ("fresh", "pooled-custom"):
            stats = {}
            for arm in ("per-band", "all-band"):
                block = sorted([r for r in shape_rows if r["connection"] == mode and r["arm"] == arm],
                               key=lambda r: r["round"])
                assert [r["round"] for r in block] == [0, 1, 2, 3] and [r["warmup"] for r in block] == [True, False, False, False]
                stats[arm] = {m: spread([r[m] for r in block[1:]]) for m in metrics}
                stats[arm]["timed_execution_ms"] = [r["execution_ms"] for r in block[1:]]
            stats["paired_execution_change_percent"] = spread([
                100 * (c / b - 1) for b, c in zip(stats["per-band"]["timed_execution_ms"],
                                                    stats["all-band"]["timed_execution_ms"], strict=True)])
            groups[mode] = stats
        result["shapes"][shape] = groups
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    opts = parser.parse_args()
    body = opts.input.read_bytes()
    write_json(opts.output, aggregate(json.loads(gzip.decompress(body) if opts.input.suffix == ".gz" else body)))
