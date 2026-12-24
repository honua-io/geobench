"""Bound how much explicit errors can have improved a score.

A closed-loop client sends its next request as soon as a refusal arrives, so fast
errors leave a server more time for successes. The bound charges each error the
longest latency observed in the row. A lead that does not survive it is no lead.
"""

from itertools import pairwise

QUANTILES = {"p50": 0.50, "p95": 0.95, "p99": 0.99}
BOUNDED_METRICS = ("rps", *QUANTILES)
NEAR_TIE_THRESHOLD = 0.02


def bounded_rate(rate, successful_time, charged_time):
    """Scale a success rate as if the clients had also spent the charged time waiting."""
    return rate * successful_time / (successful_time + charged_time)


def _interpolate(points, quantile):
    """Read a latency between known quantiles. The line lies above a tail that keeps getting steeper."""
    for (low, start), (high, end) in pairwise(points):
        if quantile <= high:
            return start + (end - start) * (quantile - low) / (high - low)
    return points[-1][1]


def error_bound(score, counts, observed):
    """Return the rate and percentiles of a row after charging its errors.

    score holds rps, p50, p95 and p99 of the successes. observed holds the mean
    latency of the successes and the longest latency of any request. counts covers
    the successes of the row and every error of the clients behind it.
    """
    successes, longest = counts["requests"] - counts["errors"], observed["longest"]
    points = [*((quantile, score[name]) for name, quantile in QUANTILES.items()), (1.0, max(longest, score["p99"]))]
    stretch = counts["requests"] / successes
    return {"rps": bounded_rate(score["rps"], successes * observed["mean"], counts["errors"] * longest),
            **{name: _interpolate(points, quantile * stretch) for name, quantile in QUANTILES.items()}}


def leads(metric, values, margin=0.0):
    """Return whether the first value beats the second by more than the relative margin."""
    high, low = values if metric in ("rps", "throughput") else reversed(values)
    return high > low * (1 + margin)


def lead_survives(metric, values, near_tie=NEAR_TIE_THRESHOLD):
    """Compare a leading server's bounded value with the plain value of the other server. A near-tie is no lead."""
    return leads(metric, values, near_tie)
