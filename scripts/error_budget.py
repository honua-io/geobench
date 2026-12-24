"""One explicit-error budget for every server, track and campaign.

An explicit error is a refused or failed request, or a protocol exception report.
A wrong answer is never part of this budget.
"""

import math

MAX_EXPLICIT_ERROR_RATE = 0.001
BUDGET_KEY = "max_explicit_error_rate"


def is_count(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0 and value == int(value))


def error_counts(errors, requests):
    if not (is_count(errors) and is_count(requests) and errors <= requests):
        raise ValueError("invalid explicit error counts")
    return {"errors": errors, "requests": requests, "rate": errors / requests if requests else 0.0}


def is_error_counts(value):
    try:
        return value["requests"] > 0 and value == error_counts(value["errors"], value["requests"])
    except (KeyError, TypeError, ValueError):
        return False


def combine_counts(counts):
    counts = list(counts)
    return error_counts(sum(c["errors"] for c in counts), sum(c["requests"] for c in counts))


def percent(rate):
    return f"{100 * rate:.4g}%"


def budget_failure(counts):
    """Return why a measurement exceeds the budget, or None."""
    if counts["rate"] <= MAX_EXPLICIT_ERROR_RATE:
        return None
    return f"{describe_counts(counts)} explicit errors, over the budget of {percent(MAX_EXPLICIT_ERROR_RATE)}"


def describe_counts(counts):
    return f"{counts['errors']:,} of {counts['requests']:,} ({percent(counts['rate'])})"


def require_current_budget(record, source):
    """Refuse evidence that was scored under another error rule."""
    recorded = record.get(BUDGET_KEY) if isinstance(record, dict) else None
    if isinstance(recorded, bool) or recorded != MAX_EXPLICIT_ERROR_RATE:
        raise ValueError(f"{source}: explicit error budget is {recorded!r}, not {MAX_EXPLICIT_ERROR_RATE}")
