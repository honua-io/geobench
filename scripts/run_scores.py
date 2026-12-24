"""Derive a published row from the score of each of its runs.

The report writes the per-run scores beside each row, and the ledger and the
publisher derive the row again with the same functions.
"""

import math
import statistics

from error_bound import BOUNDED_METRICS, QUANTILES, error_bound
from error_budget import error_counts, is_count

RUN_FIELDS = (*BOUNDED_METRICS, "scored_requests", "measured_seconds", "mean_ms", "longest_ms")


def round_metric(value):
    return None if value is None else round(float(value), 1)


def run_bound(score, counts, charged):
    """Bound one run. counts are the outcomes of the row, charged those of all its clients."""
    if not charged["errors"]:
        return None
    successes = counts["requests"] - counts["errors"]
    return error_bound(score, error_counts(charged["errors"], successes + charged["errors"]),
                       {"mean": score["mean_ms"], "longest": score["longest_ms"]})


def median_scores(scores):
    return {name: round_metric(statistics.median(score[name] for score in scores)) for name in BOUNDED_METRICS}


def median_bound(scores, bounds):
    """Return the median of the bounded runs, never better than the plain medians. A run without errors is its own bound."""
    if not any(bounds):
        return None
    plain = median_scores(scores)
    values = {name: round(statistics.median((bound or score)[name] for score, bound in zip(scores, bounds, strict=True)), 4)
              for name in BOUNDED_METRICS}
    return {name: (min if name == "rps" else max)(value, plain[name]) for name, value in values.items()}


def _is_measurement(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def score_problem(score, successes, seconds):
    """Return why the score of one run does not follow from its successes and the scheduled duration, or None."""
    if not isinstance(score, dict) or not all(_is_measurement(score.get(name)) for name in RUN_FIELDS):
        return "no finite score for every run"
    if not _is_measurement(seconds) or not seconds or score["measured_seconds"] != seconds:
        return "a measured duration that differs from the schedule"
    if not is_count(score["scored_requests"]) or not 0 < score["scored_requests"] <= successes:
        return "more scored requests than successes"
    if score["rps"] != round_metric(score["scored_requests"] / seconds):
        return "a request rate that differs from its successes and duration"
    if score["mean_ms"] > score["longest_ms"]:
        return "a mean latency over its longest latency"
    latencies = [score[name] for name in QUANTILES]
    if latencies != sorted(latencies) or latencies[-1] > round_metric(score["longest_ms"]):
        return "latency percentiles out of order"
    return None


def client_time_problem(score, successes, limit_ms):
    """A client waits for one request at a time, so its successes cannot take longer than its window and drain."""
    return "more successful time than its clients had" if successes * score["mean_ms"] > limit_ms else None
