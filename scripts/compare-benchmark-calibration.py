#!/usr/bin/env python3
"""Recompute a 4 vs 8 CPU comparison from three paired standard k6 runs."""

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median

from full_suite import (
    PLAN,
    REPORT,
    SERVERS,
    benchmark,
    benchmark_job,
    load,
    order,
    require,
)


def metrics(directory, track, scenario, server):
    raw = load(directory / f"{server}-{track}-run1.json")["metrics"]
    definition = next(d for d in REPORT["TEST_DEFINITIONS"][track]["scenarios"] if d["id"] == scenario)
    tags = {definition["tag_key"]: definition["tag_value"]}
    duration = REPORT["metric_for_tags"](raw, "http_req_duration", tags)
    requests = REPORT["metric_for_tags"](raw, "http_reqs", tags)
    require(duration and requests, f"missing k6 metrics for {track}/{scenario}/{server}")
    rps = requests["count"] / PLAN["benchmark"]["measurement"]
    p95 = duration["p(95)"]
    require(all(math.isfinite(x) and x > 0 for x in (rps, p95)), "invalid k6 metrics")
    return {"rps": rps, "p95": p95}


def identity(directory, metadata):
    # Quota and order are the only changes between treatments.
    runtimes = [load(directory / f"{server}-runtime.json") for server in SERVERS]
    return {
        "generator": {k: v for k, v in metadata["load_generator"].items() if k != "cpus"},
        "tuning": metadata["server_tuning"], "tests": metadata["tests"],
        "services": [r["services"] for r in runtimes],
        "datasets": [r["dataset_sha256"] for r in runtimes],
        "commits": [r["geobench_commit"] for r in runtimes],
    }


def compare_rows(samples):
    rows = []
    issues = []
    for (track, scenario, server), values in sorted(samples.items()):
        row = {"track": track, "scenario": scenario, "server": server, "samples": values}
        for key in ("rps", "p95"):
            four = median(s[key] for s in values["four"])
            eight = median(s[key] for s in values["eight"])
            row[key + "_delta_pct"] = 100 * (eight - four) / four
        row["eligible"] = all(abs(row[k]) <= 5 for k in ("rps_delta_pct", "p95_delta_pct"))
        if not row["eligible"]:
            issues.append(f"{track}/{scenario}/{server}: exceeds 5% median tolerance")
        rows.append(row)
    require(rows, "no calibration samples")
    return {"rows": rows, "issues": issues, "eligible": not issues}


def compare(four, eight):
    require(len(four) == len(eight) == 3 and len({p.resolve() for p in (*four, *eight)}) == 6,
            "expected three distinct pairs")
    targets = PLAN["benchmark"]["calibration"]
    samples = defaultdict(lambda: {"four": [], "eight": []})
    expected = None
    observed = set()
    for label, cpus, directories in (("four", 4, four), ("eight", 8, eight)):
        for i, directory in enumerate(directories, start=1):
            metadata = load(directory / "benchmark-metadata.json")
            tracks = metadata["tests"]
            require(tracks and set(tracks) <= targets.keys(), "unexpected calibration selection")
            jobs = [benchmark_job(track, targets[track]) for track in tracks]
            servers, hashes = benchmark(directory, {j["id"]: j for j in jobs}, cpus=cpus)
            require(servers == order(i), f"unexpected calibration order in {directory}")
            current = identity(directory, metadata)
            if expected is None:
                expected = current
            require(current == expected, "calibration inputs or deployment changed")
            for digests in hashes.values():
                for digest in digests:
                    require(digest not in observed, "duplicated calibration sample")
                    observed.add(digest)
            for track in tracks:
                for scenario in targets[track]:
                    for server in SERVERS:
                        samples[track, scenario, server][label].append(metrics(directory, track, scenario, server))
    return compare_rows(samples)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--four", type=Path, nargs=3, required=True)
    parser.add_argument("--eight", type=Path, nargs=3, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = compare(args.four, args.eight)
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
        print(f"invalid calibration evidence: {exc}", file=sys.stderr)
        return 2
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    return 0 if result["eligible"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
