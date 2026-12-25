#!/usr/bin/env python3
"""Compare a benchmark result directory against a stored baseline and flag regressions.

A regression is flagged when a statistic is worse than its baseline value by more
than the allowed threshold percentage. The script exits non-zero when any tracked
statistic regresses beyond the threshold so CI can fail the job.

The `concurrent` test is compared at each concurrency level on its own. The
baseline is the one recorded on the same CPU model, if there is one.

Usage:
  python3 scripts/check-regression.py \\
      --results-dir  results/<timestamp> \\
      --baseline     results/baselines/honua-baseline.json \\
      [--server      honua] \\
      [--tests       attribute-filter spatial-bbox concurrent] \\
      [--threshold   0.20]   # 20 % regression budget; default 0.20

record-baseline.py writes the baseline.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE
from regression_metrics import (
    COLD_START_TRACKED,
    TRACKED_METRICS,
    campaign_statistics,
    cold_start_statistics,
    validate_results_complete,
)

ERROR_METRICS = {"errors.rate", "http_req_failed.rate"}
DIRECTIONS = {key: direction for _, key, direction in TRACKED_METRICS} | dict(COLD_START_TRACKED)
NEGLIGIBLE = 1e-9


def usable_baseline(baseline: dict) -> bool:
    """A baseline saved under the current budget has had each row checked against it. An older one must have no failed request."""
    budgeted = baseline.get(BUDGET_KEY) == MAX_EXPLICIT_ERROR_RATE
    medians = [baseline, *baseline.get("by_cpu_model", {}).values()]
    rates = [values.get(key) for median in medians for values in median.get("metrics", {}).values()
             for key in ("errors.rate", "http_req_failed.rate")]
    return baseline.get("valid") is not False and all(
        rate is not None and (rate == 0 or budgeted) for rate in rates)


def matching_baseline(baseline: dict, cpu_model: str | None) -> tuple[dict, str]:
    """Return the medians of the same CPU model, or else of all campaigns, and a description."""
    if cpu_model in baseline.get("by_cpu_model", {}):
        return baseline["by_cpu_model"][cpu_model], f"Compared with the median of the campaigns on {cpu_model}."
    return baseline, (f"::warning::Too few baseline campaigns on {cpu_model or 'an unknown CPU model'}. Compared with the median of all "
                      "campaigns, so a slow machine can fail and a fast one can hide a regression.")


def measured_cpu_model(results_dir: Path, server: str) -> str | None:
    runtime = results_dir / f"{server}-runtime.json"
    return json.loads(runtime.read_text())["host"].get("cpu_model") if runtime.exists() else None


def regression_ratio(key: str, current: float, base: float) -> float:
    """Return how much worse the current value is, as a fraction of the baseline."""
    if DIRECTIONS[key] == "higher_is_better":
        return (base - current) / base if base > NEGLIGIBLE else 0.0
    # The error budget already limits each row, so a change of a tiny error rate is absolute.
    if key in ERROR_METRICS or base <= NEGLIGIBLE:
        return current - base
    return (current - base) / base


def compare_row(label: str, current: dict[str, float], base: dict[str, float], threshold: float) -> list[str]:
    """Print each statistic within the threshold, and return the others."""
    regressions = []
    for key, value in current.items():
        if base.get(key) is None:
            regressions.append(f"UNCOMPARED {label} {key}: the baseline has no value")
            continue
        change = value - base[key]
        if base[key] > NEGLIGIBLE and key not in ERROR_METRICS:
            change /= base[key]
        summary = f"{label} {key}: current={round(value, 3)} base={round(base[key], 3)} ({change:+.1%})"
        if regression_ratio(key, value, base[key]) > threshold:
            regressions.append(f"REGRESSION {summary}")
        else:
            print(f"  OK  {summary}")
    return regressions


def check_regression(
    results_dir: Path,
    baseline: dict,
    server: str,
    tests: list[str],
    threshold: float,
    cold_start_path: Path | None,
) -> list[str]:
    """Return a list of regression descriptions; empty list means all-clear."""
    current = campaign_statistics(results_dir, server, tests)
    stored = baseline["metrics"]
    regressions = [f"UNCOMPARED {server}/{row}: measured for the baseline only" for row in stored
                   if row not in current and row.partition("{")[0] in tests]
    for row, values in current.items():
        if row in stored:
            regressions.extend(compare_row(f"{server}/{row}", values, stored[row], threshold))
        else:
            regressions.append(f"UNCOMPARED {server}/{row}: the baseline has no such row")
    if cold_start_path:
        regressions.extend(compare_row("cold_start", cold_start_statistics(cold_start_path),
                                       baseline.get("cold_start", {}), threshold))
    return regressions


def main() -> int:
    parser = argparse.ArgumentParser(description="Check benchmark regression against a stored baseline.")
    parser.add_argument("--results-dir", required=True, type=Path, help="Directory containing k6 result JSON files.")
    parser.add_argument("--baseline", required=True, type=Path, help="Path to baseline JSON file.")
    parser.add_argument("--server", default="honua", help="Server name (default: honua).")
    parser.add_argument(
        "--tests",
        nargs="*",
        default=["attribute-filter", "spatial-bbox", "concurrent"],
        help="Test names to check.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.20,
        help="Regression threshold as a fraction, e.g. 0.20 = 20%% (default 0.20).",
    )
    parser.add_argument(
        "--cold-start",
        type=Path,
        default=None,
        help="Path to cold-start JSON produced by measure-cold-start.sh.",
    )
    parser.add_argument(
        "--expected-runs",
        type=int,
        default=0,
        help="Require at least this many result JSON files per selected test.",
    )
    args = parser.parse_args()

    results_dir = args.results_dir
    if not results_dir.exists():
        print(f"ERROR: results directory not found: {results_dir}", file=sys.stderr)
        return 1

    if not args.baseline.exists():
        print(f"ERROR: baseline not found: {args.baseline}", file=sys.stderr)
        return 1

    completeness_failures = validate_results_complete(
        results_dir=results_dir,
        server=args.server,
        tests=args.tests,
        expected_runs=args.expected_runs,
        cold_start_path=args.cold_start,
    )
    if completeness_failures:
        print(f"FAILED — {len(completeness_failures)} completeness issue(s) detected:")
        for failure in completeness_failures:
            print(f"  {failure}")
        return 1

    print(f"Loading baseline from {args.baseline}")
    baseline = json.loads(args.baseline.read_text())
    if not usable_baseline(baseline):
        print("FAILED — stored baseline is invalid or contains failed requests outside the current error budget; establish a valid baseline.")
        return 1

    reference, description = matching_baseline(baseline, measured_cpu_model(results_dir, args.server))
    print(f"Checking {args.server} results in {results_dir} (threshold={args.threshold*100:.0f}%)...")
    print(description)
    print()

    regressions = check_regression(
        results_dir=results_dir,
        baseline=reference,
        server=args.server,
        tests=args.tests,
        threshold=args.threshold,
        cold_start_path=args.cold_start,
    )

    print()
    if regressions:
        print(f"FAILED — {len(regressions)} regression(s) detected:")
        for r in regressions:
            print(f"  {r}")
        return 1

    print("PASSED — no regressions beyond threshold.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
