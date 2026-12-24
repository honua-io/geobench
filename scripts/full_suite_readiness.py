"""Privately account for each planned primary comparison, including incomplete runs.

Reads the archive index, never a saved coverage summary. This diagnostic produces
no performance figures and cannot authorize publication.
"""

import argparse
import json
from pathlib import Path

import full_suite as suite
import full_suite_report as report


def flag_comparability(cells, coverage):
    """Apply the same exclusions as the review reader without changing timing coverage."""
    primary = {name: {"status": "compared" if row["status"] == "timed" else row["status"]}
               for name, row in cells.items()}
    additional = {name: {"status": "withheld"} for name in coverage.get("supplemental_withheld_cells", [])}
    report.flag_conflicts(primary, additional, coverage.get("shared_raster_requests", []))
    report.flag_endpoint_differences(primary, coverage.get("tile_cache_tiers", {}))
    for name, row in primary.items():
        for field in ("diagnostic_reason", "cautions"):
            if field in row:
                cells[name][field] = row[field]


def build(path, *, replay_workers=1):
    plan = suite.inventory()
    repetitions = {job["id"]: job.get("repetitions", plan["repetitions"]) for job in plan["jobs"]}
    cells = {f"{job['id']}/{scenario}": {"clients": clients, "status": "missing"}
             for job in plan["jobs"] for scenario, clients in job["scenarios"].items()}
    suite.require(len(cells) == plan["cells"], "duplicate planned comparison")
    issues = []

    def result():
        counts = dict.fromkeys(("timed", "unsupported", "invalid", "untimed", "missing"), 0)
        for row in cells.values():
            counts[row["status"]] += 1
        equal_work = sum(row["status"] == "timed" and not row.get("diagnostic_reason") and not row.get("cautions")
                         for row in cells.values())
        return {"planned": len(cells), "counts": counts, "equal_work": equal_work, "issues": issues, "cells": cells}

    try:
        coverage = suite.verify(path, replay_workers=replay_workers)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        issues.append(f"invalid index: {exc}")
        return result()

    issues.extend(coverage["issues"])
    unsupported = set(coverage["unsupported_cells"])
    invalid = set(coverage["invalid_cells"])
    missing = set(coverage["unaccounted"])
    untimed = set(coverage.get("untimed", {}))
    excluded = unsupported | invalid | missing | untimed
    candidates = cells.keys() - excluded
    suite.require(len(cells) == coverage["planned"] and excluded <= cells.keys()
                  and len(excluded) == len(unsupported) + len(invalid) + len(missing) + len(untimed)
                  and excluded == set(coverage["missing"]) and len(candidates) == coverage["covered"],
                  "inconsistent verifier coverage")
    suite.require(coverage["complete"] == (not excluded and not issues)
                  and coverage["accounted"] == (not missing and not issues),
                  "inconsistent verifier decision")

    # Only the verifier's accepted, paired support probes can explain exclusions.
    receipts = {}
    for gap in coverage["unsupported"]:
        for scenario in gap["scenarios"]:
            name = f"{gap['job']}/{scenario}"
            found = receipts.setdefault(name, {})
            suite.require(name in unsupported and gap["server"] not in found, "duplicate or unexpected support receipt")
            found[gap["server"]] = gap["receipt"]
    suite.require(receipts.keys() == unsupported, "missing verified support receipt")
    for name, found in receipts.items():
        cells[name].update(status="unsupported", receipts=found)

    for status, names in (("invalid", invalid), ("untimed", untimed)):
        for name in names:
            explanation = report.reason(name, coverage)
            suite.require(explanation, f"missing exclusion reason for {name}")
            cells[name].update(status=status, reason=explanation)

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
    flag_comparability(cells, coverage)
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
