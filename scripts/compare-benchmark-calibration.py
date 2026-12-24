#!/usr/bin/env python3
"""Recompute a 4 vs 8 CPU comparison from three paired standard k6 runs."""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median

from benchmark_findings import BenchmarkFindings
from full_suite import benchmark
from full_suite import benchmark_metrics as metrics
from full_suite_deployment import benchmark_identity
from full_suite_plan import PLAN, SERVERS, benchmark_job, load, order, require


def rejected_row(cell, failures):
    """A trial over the error budget says nothing about the generator. Name its server instead of its speed."""
    track, scenario, server = cell
    details = [f"{server} {failure}" for failure in failures]
    return {"track": track, "scenario": scenario, "server": server, "samples": {}, "details": details,
            "rps_delta_pct": None, "p95_delta_pct": None, "eligible": False}


def compare_rows(samples, rejected=None):
    """Compare the medians of each cell. rejected maps the cells of failed trials to their reasons."""
    rows = [rejected_row(cell, failures) for cell, failures in sorted((rejected or {}).items())]
    issues = [f"{row['track']}/{row['scenario']}/{row['server']}: {'; '.join(row['details'])}" for row in rows]
    samples = {cell: values for cell, values in samples.items() if cell not in (rejected or {})}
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
    rejected = defaultdict(list)
    expected = None
    observed = set()
    for label, cpus, directories in (("four", 4, four), ("eight", 8, eight)):
        for i, directory in enumerate(directories, start=1):
            metadata = load(directory / "benchmark-metadata.json")
            tracks = metadata["tests"]
            require(tracks and set(tracks) <= targets.keys(), "unexpected calibration selection")
            jobs = [benchmark_job(track, targets[track]) for track in tracks]
            findings = BenchmarkFindings()
            servers, hashes = benchmark(directory, {j["id"]: j for j in jobs}, cpus=cpus, findings=findings)
            require(servers == order(i), f"unexpected calibration order in {directory}")
            current = benchmark_identity(directory, metadata), metadata["tests"]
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
                        if reasons := findings.failed_servers(f"benchmark-{track}/{scenario}").get(server):
                            rejected[track, scenario, server].extend(f"on {cpus} CPUs, trial {i}: {reason}" for reason in reasons)
                        else:
                            samples[track, scenario, server][label].append(metrics(directory, track, scenario, server))
    return compare_rows(samples, rejected)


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
