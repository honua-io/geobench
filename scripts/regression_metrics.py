"""Statistics that the regression check compares, and the checks that every compared run must pass."""

from __future__ import annotations

import json
import statistics
from pathlib import Path

from k6_results import classifies_errors, file_failures, rate_value, split_metric

MIXED_LEVEL_TEST = "concurrent"
# The median of three ignores one disturbed campaign.
MINIMUM_CAMPAIGNS_PER_CPU = 3
COMPARED_METRICS = ("http_req_duration", "successful_duration", "http_reqs", "errors", "explicit_errors", "http_req_failed")

# Metrics extracted per test (result file).  Keys match k6 summary JSON fields.
TRACKED_METRICS: list[tuple[str, str, str]] = [
    # (result_path, baseline_key, direction)
    # direction: "lower_is_better" or "higher_is_better"
    ("http_req_duration.med", "http_req_duration.med", "lower_is_better"),
    ("http_req_duration.p(95)", "http_req_duration.p(95)", "lower_is_better"),
    ("http_req_duration.p(99)", "http_req_duration.p(99)", "lower_is_better"),
    ("http_reqs.rate", "http_reqs.rate", "higher_is_better"),
    ("errors.value", "errors.rate", "lower_is_better"),
    ("http_req_failed.value", "http_req_failed.rate", "lower_is_better"),
]

COLD_START_TRACKED: list[tuple[str, str]] = [
    ("cold_start_healthy.median_ms", "lower_is_better"),
    ("cold_start_first_request.median_ms", "lower_is_better"),
]


def extract_metric(metrics: dict, dotted_key: str) -> float | None:
    """Extract a nested value from k6 summary metrics using a dotted key.

    E.g. "http_req_duration.p(95)" → metrics["http_req_duration"]["p(95)"]
    """
    parts = dotted_key.split(".", 1)
    top = metrics.get(parts[0])
    if top is None:
        return None
    if len(parts) == 1:
        # Scalar metric
        if isinstance(top, (int, float)):
            return float(top)
        if isinstance(top, dict):
            # Explicit membership checks: an `or`-chain would drop a legitimate
            # 0.0 and fall through to the next field.
            if "value" in top:
                v = top["value"]
            elif "rate" in top:
                v = top["rate"]
            elif "count" in top:
                v = top["count"]
            else:
                v = None
            return float(v) if v is not None else None
        return None
    sub_key = parts[1]
    if isinstance(top, dict):
        if parts[0] in ("errors", "http_req_failed") and sub_key in ("value", "rate"):
            return rate_value(top)
        v = top.get(sub_key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def successful_traffic(metrics: dict) -> dict:
    """Judge latency and rate on successes. Without errors the values equal those of all requests."""
    failed, rate = rate_value(metrics.get("errors")), extract_metric(metrics, "http_reqs.rate")
    if not classifies_errors(metrics) or failed is None or rate is None:
        return metrics
    return {**metrics, "http_req_duration": metrics.get("successful_duration"), "http_reqs": {"rate": rate * (1 - failed)}}


def compared_rows(test: str, metrics: dict) -> dict[str, dict]:
    """Return the metrics of each row that is compared on its own.

    A median over every concurrency level falls between two of them. It jumps
    when their request counts shift, and can stay still while one level slows.
    The rows of the levels also leave out the warmup.
    """
    if test != MIXED_LEVEL_TEST:
        return {test: metrics}
    levels = sorted(int(tags["concurrency"]) for base, tags in map(split_metric, metrics)
                    if base == "http_reqs" and tags.keys() == {"concurrency"})
    suffixes = [f"{{concurrency:{level}}}" for level in levels]
    return {test + suffix: {name: metrics[name + suffix] for name in COMPARED_METRICS if name + suffix in metrics}
            for suffix in suffixes}


def run_statistics(path: Path, test: str) -> dict[str, dict[str, float | None]]:
    """Return every tracked statistic of one k6 summary, by row."""
    rows = compared_rows(test, json.loads(path.read_text()).get("metrics", {}))
    return {row: {baseline_key: extract_metric(successful_traffic(metrics), result_key)
                  for result_key, baseline_key, _ in TRACKED_METRICS}
            for row, metrics in rows.items()}


def result_files(results_dir: Path, server: str, test: str) -> list[Path]:
    return sorted(results_dir.glob(f"{server}-{test}-run[0-9]*.json"))


def median_statistics(samples: list[dict[str, dict[str, float]]]) -> dict[str, dict[str, float]]:
    """Return the median of each statistic over samples that all have the same rows."""
    return {row: {key: statistics.median(sample[row][key] for sample in samples) for key in values}
            for row, values in samples[0].items()}


def campaign_statistics(results_dir: Path, server: str, tests: list[str]) -> dict[str, dict[str, float]]:
    """Return the median of the repetitions of one campaign that passed validate_results_complete."""
    statistics_by_row: dict[str, dict[str, float]] = {}
    for test in tests:
        statistics_by_row.update(median_statistics(
            [run_statistics(path, test) for path in result_files(results_dir, server, test)]))
    return statistics_by_row


def campaign_medians(campaigns: list[dict]) -> dict:
    """Return the median campaign, for each statistic."""
    if len({frozenset(campaign["metrics"]) for campaign in campaigns}) != 1:
        raise ValueError("the campaigns measured different rows")
    combined = median_statistics([{**campaign["metrics"], "cold_start": campaign["cold_start"]} for campaign in campaigns])
    return {"cold_start": combined.pop("cold_start"), "metrics": combined}


def cpu_medians(campaigns: list[dict]) -> dict[str, dict]:
    """Return the median campaign of every CPU model that has enough campaigns."""
    by_model: dict[str, list[dict]] = {}
    for campaign in campaigns:
        by_model.setdefault(campaign["cpu_model"], []).append(campaign)
    return {model: campaign_medians(same) for model, same in sorted(by_model.items())
            if len(same) >= MINIMUM_CAMPAIGNS_PER_CPU}


def cold_start_statistics(path: Path) -> dict[str, float]:
    recorded = json.loads(path.read_text())
    found = {}
    for key, _ in COLD_START_TRACKED:
        section, _, field = key.partition(".")
        found[key] = float(recorded[section][field])
    return found


def validate_results_complete(
    results_dir: Path,
    server: str,
    tests: list[str],
    expected_runs: int,
    cold_start_path: Path | None,
) -> list[str]:
    """Return validation failures for missing result files or tracked metrics."""
    failures: list[str] = []

    for test in tests:
        run_files = result_files(results_dir, server, test)
        if not run_files:
            failures.append(f"MISSING {server}/{test}: no result files found")
            continue
        if expected_runs > 0 and len(run_files) < expected_runs:
            failures.append(
                f"MISSING {server}/{test}: expected {expected_runs} result files, found {len(run_files)}"
            )
        rows_by_run = {}
        for path in run_files:
            failures.extend(f"INVALID {path.name}: {reason}" for reason in file_failures(path))
            try:
                rows = run_statistics(path, test)
            except (OSError, ValueError, AttributeError, TypeError) as exc:
                failures.append(f"INVALID {path.name}: {exc}")
                continue
            rows_by_run[path.name] = rows.keys()
            # Every run must contain every metric; a median must not hide a broken run.
            failures.extend(f"MISSING {path.name} {row} {key}" for row, values in rows.items()
                            for key, value in values.items() if value is None)
        if not all(rows_by_run.values()) or len(set(map(frozenset, rows_by_run.values()))) > 1:
            failures.append(f"MISSING {server}/{test}: runs without the same measured rows")

    if cold_start_path:
        if not cold_start_path.exists():
            failures.append(f"MISSING cold-start results: {cold_start_path}")
        else:
            try:
                cold_start_statistics(cold_start_path)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                failures.append(f"INVALID cold-start results {cold_start_path}: {exc!r}")

    return failures
