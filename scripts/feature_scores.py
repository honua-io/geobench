"""Derive the score, the error bound and the server ratios of a feature row from the values it stores."""

import math
from itertools import pairwise

from error_bound import QUANTILES, bounded_rate
from error_budget import is_count

SERVERS = ("honua", "geoserver")


def quantile_rank(count, quantile):
    """Return the 1-based rank of a nearest-rank quantile."""
    return max(1, math.ceil(count * quantile))


def bounded_throughput(row, duration):
    """Charge each explicit error the longest latency of the row."""
    successes, errors = sum(row["requests"].values()), row["explicit_errors"]["errors"]
    return bounded_rate(successes / duration, row["latency_sum_ms"], errors * row["longest_ms"])


def _is_measurement(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _ordered_percentiles(values):
    return (isinstance(values, dict) and all(_is_measurement(values.get(name)) for name in QUANTILES)
            and all(low <= high for low, high in pairwise(values[name] for name in QUANTILES)))


def _sum_matches_percentiles(row, successes):
    """Every latency lies between the percentiles around its rank, which limits their sum on both sides."""
    ranks = [0, *(quantile_rank(successes, quantile) for quantile in QUANTILES.values()), successes]
    values = [0, *(row["latency_ms"][name] for name in QUANTILES), row["longest_ms"]]
    spans = [(high - low, floor, ceiling) for (low, high), (floor, ceiling) in
             zip(pairwise(ranks), pairwise(values), strict=True)]
    # A percentile is itself a sample, so the last latency of each span equals its ceiling.
    lowest = sum((count - 1) * floor + ceiling for count, floor, ceiling in spans[:-1] if count)
    lowest += spans[-1][0] * spans[-1][1]
    highest = sum(count * ceiling for count, _, ceiling in spans)
    slack = 1e-9 * highest
    return lowest - slack <= row["latency_sum_ms"] <= highest + slack


def _bound_problem(row, successes, duration):
    """Check the bounded throughput exactly and each bounded percentile against the rank it moved to."""
    errors, bound = row["explicit_errors"]["errors"], row.get("error_bound")
    if not errors:
        return "an error bound without explicit errors" if bound is not None else None
    if not _ordered_percentiles(bound) or bound.get("throughput") != bounded_throughput(row, duration):
        return "an error bound that differs from its errors and latencies"
    for name, quantile in QUANTILES.items():
        rank, plain = quantile_rank(successes + errors, quantile), row["latency_ms"][name]
        lowest = row["longest_ms"] if rank > successes else plain
        highest = plain if rank == quantile_rank(successes, quantile) else row["longest_ms"]
        if not lowest <= bound[name] <= highest:
            return "an error bound that differs from its errors and latencies"
    return None


def score_problem(row, duration):
    """Return why a scored row does not follow from its own successes, latencies and window, or None."""
    requests = row.get("requests")
    if row.get("wrong_answers") != 0 or row.get("failures") != []:
        return "wrong answers or failures in a scored repetition"
    if not isinstance(requests, dict) or not all(map(is_count, requests.values())) or not sum(requests.values()):
        return "no successes for every repetition"
    successes = sum(requests.values())
    if row.get("throughput") != successes / duration:
        return "a throughput that differs from its successes and window"
    if row.get("counts", {}).get("measurement") != successes + row.get("errors_before_drain", -1):
        return "successes that differ from its outcome counts"
    if (not _ordered_percentiles(row.get("latency_ms"))
            or ("http_req_duration_ms" in row and not _ordered_percentiles(row["http_req_duration_ms"]))):
        return "latency percentiles out of order"
    if (not all(_is_measurement(row.get(name)) for name in ("latency_sum_ms", "longest_ms"))
            or row["longest_ms"] < row["latency_ms"]["p99"] or not _sum_matches_percentiles(row, successes)):
        return "a latency sum or longest latency that differs from its percentiles"
    return _bound_problem(row, successes, duration)


def _ratio(first, second):
    return first / second if second else None


def paired_ratio(rows):
    """Return Honua's throughput and percentiles over those of GeoServer in one repetition."""
    honua, geoserver = (rows[server] for server in SERVERS)
    ratios = {"honua_over_geoserver_throughput": _ratio(honua["throughput"], geoserver["throughput"])}
    for field, label in (("latency_ms", ""), ("http_req_duration_ms", "http_req_duration_")):
        if honua.get(field) and geoserver.get(field):
            ratios.update({f"honua_over_geoserver_{label}{name}": _ratio(honua[field][name], geoserver[field][name])
                           for name in QUANTILES})
    return ratios


def paired_ratios(scenario, repetitions):
    """Return the ratios of every repetition that both servers scored. repetitions maps a server to its rows."""
    if set(repetitions) != set(SERVERS):
        return []
    by_number = {server: {row["repetition"]: row for row in rows} for server, rows in repetitions.items()}
    shared = sorted(by_number[SERVERS[0]].keys() & by_number[SERVERS[1]].keys())
    return [{"scenario": scenario, "repetition": number,
             **paired_ratio({server: rows[number] for server, rows in by_number.items()})} for number in shared]
