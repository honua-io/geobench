"""Privately account for each planned primary comparison, including incomplete runs.

Reads the archive index, never a saved coverage summary. This diagnostic produces
no performance figures and cannot authorize publication.
"""

import argparse
import json
from pathlib import Path

import full_suite as suite
import full_suite_report as report


def build(path, *, replay_workers=1):
    plan = suite.inventory()
    repetitions = {job["id"]: job.get("repetitions", plan["repetitions"]) for job in plan["jobs"]}
    cells = {f"{job['id']}/{scenario}": {"clients": clients, "status": "missing"}
             for job in plan["jobs"] for scenario, clients in job["scenarios"].items()}
    suite.require(len(cells) == plan["cells"], "duplicate planned comparison")
    issues = []

    def result():
        counts = dict.fromkeys(("timed", "unsupported", "invalid", "missing"), 0)
        for row in cells.values():
            counts[row["status"]] += 1
        return {"planned": len(cells), "counts": counts, "issues": issues, "cells": cells}

    try:
        coverage = suite.verify(path, replay_workers=replay_workers)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        issues.append(f"invalid index: {exc}")
        return result()

    issues.extend(coverage["issues"])
    unsupported = set(coverage["unsupported_cells"])
    invalid = set(coverage["invalid_cells"])
    missing = set(coverage["unaccounted"])
    excluded = unsupported | invalid | missing
    candidates = cells.keys() - excluded
    suite.require(len(cells) == coverage["planned"] and excluded <= cells.keys()
                  and len(excluded) == len(unsupported) + len(invalid) + len(missing)
                  and excluded == set(coverage["missing"]) and len(candidates) == coverage["covered"],
                  "inconsistent verifier coverage")
    suite.require(coverage["complete"] == (not excluded and not issues)
                  and coverage["accounted"] == (not missing and not issues),
                  "inconsistent verifier decision")

    # Only the verifier's accepted, paired support probes can explain exclusions.
    for gap in coverage["unsupported"]:
        for scenario in gap["scenarios"]:
            name = f"{gap['job']}/{scenario}"
            suite.require(name in unsupported, "duplicate or unexpected support receipt")
            unsupported.remove(name)
            cells[name].update(status="unsupported", server=gap["server"], receipt=gap["receipt"])
    suite.require(not unsupported, "missing verified support receipt")

    for name in invalid:
        explanation = report.reason(name, coverage)
        suite.require(explanation, f"missing exclusion reason for {name}")
        cells[name].update(status="invalid", reason=explanation)

    # A verifier issue (e.g. absent calibration) can leave 'covered' positive.
    # Require all pairs again via the review reader before marking any row timed.
    if candidates and not issues:
        try:
            rows = report.measurements(suite.load(path), path.parent, candidates)
            for name in candidates:
                expected = repetitions[name.split("/", 1)[0]]
                suite.require(rows[name]["pairs"] == expected, f"incomplete pairs for {name}")
        except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, ArithmeticError) as exc:
            issues.append(f"invalid paired measurements: {exc}")
    for name in candidates:
        if issues:
            cells[name].update(status="invalid", reason="Withheld pending resolution of archive issues")
        else:
            cells[name].update(status="timed")
    return result()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("--replay-workers", type=int, choices=range(1, 11), default=1)
    args = parser.parse_args(argv)
    summary = build(args.index, replay_workers=args.replay_workers)
    print(json.dumps(summary, indent=2, allow_nan=False))
    return int(bool(summary["issues"]) or summary["counts"]["timed"] != summary["planned"])


if __name__ == "__main__":
    raise SystemExit(main())
