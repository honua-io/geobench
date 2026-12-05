#!/usr/bin/env python3
"""Summarize the first warm block and six counterbalanced tile blocks."""
import argparse
import csv
import json
import re
from collections import Counter
from itertools import permutations
from pathlib import Path
from statistics import median

from inspect_plan import compact
from probe import FIRST_SHARED_STEP

LINE_HTTP_BODIES = {
    "full": (704718, "38b86e117ed3db8709e121c3fc992c2770bb97a27ce3f9851c292de2948c4373"),
    "dense": (24771, "e83508c6188995536256ddc24bd66f24bbab48c64901d7a64571c07f080ad607"),
}


def records(path):
    with path.open(newline="") as source:
        return list(csv.DictReader(source))


def database_metadata(path):
    versions, image = path.read_text().splitlines()
    database = {"postgresql": versions.split()[1]}
    for library in ("POSTGIS", "GEOS", "PROJ", "LIBPROTOBUF", "WAGYU"):
        match = re.search(rf'{library}="([^" ]+)', versions)
        if not match:
            raise ValueError(f"Missing {library} version")
        database[library.lower()] = match[1]
    database["image_digests"] = json.loads(image.split("] ", 1)[0] + "]")
    return database


def scenario(rows, arms):
    samples = {}
    for row in rows:
        samples.setdefault(int(row["block"]), []).append(row)
    if sorted(samples) != list(range(7)):
        raise ValueError("Expected one warm-up and six comparison blocks")
    paired = []
    orders = Counter()
    for block, entries in sorted(samples.items()):
        entries.sort(key=lambda row: int(row["position"]))
        order = [row["arm"] for row in entries]
        if len(order) != len(arms) or set(order) != set(arms):
            raise ValueError(f"Incomplete arm order in block {block}")
        if block > 0:
            orders[tuple(order)] += 1
        paired.append({"block": block, "arm_order": order, "ms": [float(row["ms"]) for row in entries]})
    expected_orders = list(permutations(arms))
    if orders != {order: 6 // len(expected_orders) for order in expected_orders}:
        raise ValueError("Unbalanced arm order")
    observed = {(row["budget"], row["step"], row["bytes"], row["sha256"]) for row in rows}
    if len(observed) != 1:
        raise ValueError("Budget or tile output differs across paired samples")
    budget, step, byte_count, digest = observed.pop()
    times = [{r["arm"]: float(r["ms"]) for r in samples[block]} for block in range(1, 7)]
    medians = {arm: round(median(t[arm] for t in times), 3) for arm in arms}
    savings = {}
    wins = {}
    for arm in arms[1:]:
        savings[arm] = round(median((t["current"]-t[arm])*100/t["current"] for t in times), 2)
        wins[arm] = sum(t[arm] < t["current"] for t in times)
    return {"budget": int(budget), "step": int(step), "bytes": int(byte_count), "sha256": digest,
            "median_ms": medians, "median_paired_reduction_percent": savings,
            "faster_blocks_out_of_six": wins, "observations": paired}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--shape", choices=["line", "polygon"], default="line")
    parser.add_argument("--mode", choices=["all", "geometry"], default="all")
    args = parser.parse_args()
    arms = (["current", "share_geometry_retries"] if args.mode == "geometry" else
            ["current", "share_all", "share_retries"])
    directory = args.directory
    data = records(directory / "pairs.csv") + records(directory / "small-full.csv")
    names = sorted({r["name"] for r in data})
    if names != ["dense", "full", "small_full", "strip_only"]:
        raise ValueError("Missing or unexpected scenario")
    hashes = records(directory / "hashes.csv")
    passes = []
    for i in range(7):
        rows = [r for r in hashes if int(r["step"]) == i]
        if sorted(r["arm"] for r in rows) != ["current", "shared"]:
            raise ValueError(f"Missing pass {i}")
        if len({(r["bytes"], r["sha256"]) for r in rows}) != 1:
            raise ValueError(f"Size or SHA-256 mismatch in pass {i}")
        passes.append({"step": i, "bytes": int(rows[0]["bytes"]), "sha256": rows[0]["sha256"]})
    report = {"database": database_metadata(directory / "database.txt"), "mode": args.mode,
              "shape": args.shape, "steps_on_1000_features": passes,
              "scenarios": {name: scenario([r for r in data if r["name"] == name], arms) for name in names}}
    dense_step = report["scenarios"]["dense"]["step"]
    if not 2 <= dense_step <= 6:
        raise ValueError("Dense budget did not exercise geometry retries")
    for name, expected_step in (("full", 0), ("small_full", 0), ("strip_only", 1)):
        if report["scenarios"][name]["step"] != expected_step:
            raise ValueError(f"Unexpected accepted pass for {name}")
    for name in ("dense", "full", "strip_only"):
        actual = report["scenarios"][name]
        expected = passes[actual["step"]]
        if any(actual[key] != expected[key] for key in ("bytes", "sha256")):
            raise ValueError(f"Reference pass SHA-256 or length differs for {name}")
    if args.shape == "line":
        for name, expected in LINE_HTTP_BODIES.items():
            actual = report["scenarios"][name]
            if (actual["bytes"], actual["sha256"]) != expected:
                raise ValueError(f"Selected {name} result differs from the recorded HTTP body")
    expected_plans = [f"current-{step}" for step in range(dense_step + 1)] + arms[1:]
    report["plan"] = {
        name: compact(json.loads((directory / f"plan-{name}.json").read_text())) for name in expected_plans
    }
    for arm in arms[1:]:
        expected = {f"CTE p{i}": int(i <= dense_step) for i in range(FIRST_SHARED_STEP[arm], 7)}
        if report["plan"][arm]["mvt_cte_loops"] != expected:
            raise ValueError(f"Unexpected evaluated passes in the {arm} plan")
    report["decode"] = {}
    for name, expected_keys in (("full", {"objectid", "id", "label"}), ("dense", {"objectid"})):
        budget = str(report["scenarios"][name]["budget"])
        decoded = json.loads((directory / f"decode-{budget}.json").read_text())
        if (decoded["geometry_type"] != args.shape or decoded["features"] != 1000 or
                decoded["ordered_ids"] != "1..1000" or set(decoded["keys"]) != expected_keys):
            raise ValueError(f"Unexpected decoded {name} tile")
        report["decode"][budget] = decoded
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
