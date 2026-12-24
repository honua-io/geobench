"""Attribute every row over the explicit-error budget and disclose every explicit error.

A cell is one server's measurement of one row. A server over the budget fails its
own cell. Every other server keeps its measurement, and only the comparisons with
the failed cell are invalid.
"""

from collections import Counter, defaultdict
from itertools import combinations

from error_bound import BOUNDED_METRICS, NEAR_TIE_THRESHOLD, lead_survives, leads
from error_budget import budget_failure, combine_counts, describe_counts, percent

WORKLOAD_PREFIX = "workload:"


def _over_budget(tests):
    """Return one server's reasons per (test, scenario). Each run is its own measurement."""
    reasons = {}
    for test, scenarios in tests.items():
        for scenario, runs in scenarios.items():
            found = [f"{run}: {reason}" for run, metrics in sorted(runs.items())
                     if "explicit_errors" in metrics and (reason := budget_failure(metrics["explicit_errors"]))]
            if found:
                reasons[test, scenario] = found
    # A failed concurrency level leaves none of its workloads comparable.
    for scenario in tests.get("concurrent", {}):
        level = scenario.removeprefix(WORKLOAD_PREFIX).split(":")[0]
        if scenario.startswith(WORKLOAD_PREFIX) and ("concurrent", level) in reasons:
            reasons["concurrent", scenario] = [*reasons.get(("concurrent", scenario), []), *(
                f"level {level}, {reason}" for reason in reasons["concurrent", level])]
    return reasons


def values_by_run(runs, key="explicit_errors"):
    return {run: metrics[key] for run, metrics in sorted(runs.items()) if key in metrics}


def take_failed_cells(runs_by_server):
    """Remove the cells over the budget from the scored runs and return them with their counts."""
    failed = []
    for server, tests in runs_by_server.items():
        for (test, scenario), reasons in sorted(_over_budget(tests).items()):
            counts = values_by_run(tests[test].pop(scenario))
            failed.append({"test": test, "scenario": scenario, "server": server, "status": "failed", "reasons": reasons,
                           "explicit_errors": combine_counts(counts.values()), "explicit_errors_by_run": counts})
    return failed


def pair_verdicts(measured, failed):
    """Return an invalid verdict for each pair of servers in which either cell of a row failed.

    measured maps each server with a scored cell to its counts, failed maps each
    other server to its failed cell.
    """
    counts = {**measured, **{server: cell["explicit_errors"] for server, cell in failed.items()}}
    verdicts = []
    for pair in combinations(sorted(counts), 2):
        responsible = [server for server in pair if server in failed]
        if responsible:
            verdicts.append({"servers": list(pair), "verdict": "invalid", "responsible": responsible,
                             "reasons": [f"{server} {reason}" for server in responsible for reason in failed[server]["reasons"]],
                             "explicit_errors": {server: counts[server] for server in pair}})
    return verdicts


def invalid_rows(results, failed_cells):
    failed = defaultdict(dict)
    for cell in failed_cells:
        failed[cell["test"], cell["scenario"]][cell["server"]] = cell
    rows = []
    for (test, scenario), cells in sorted(failed.items()):
        measured = {server: tests[test][scenario]["explicit_errors"] for server, tests in results.items()
                    if scenario in tests.get(test, {}) and server not in cells}
        rows.extend({"test": test, "scenario": scenario, **verdict} for verdict in pair_verdicts(measured, cells))
    return rows


def responsibility(rows):
    """Count the invalid rows of each responsible server. A row with two of them counts for both."""
    return dict(sorted(Counter(server for row in rows for server in row["responsible"]).items()))


def describe_responsibility(rows):
    return "Invalid rows by responsible server: " + (
        ", ".join(f"{server} {count}" for server, count in responsibility(rows).items()) or "none") + "."


def describe_servers(counts):
    return "; ".join(f"{server} {describe_counts(value)}" for server, value in counts.items() if value["errors"])


def failed_with_level(cell):
    """Return whether a workload failed only because its concurrency level did."""
    return not any(map(budget_failure, cell["explicit_errors_by_run"].values()))


def metric_cells(rows, metric):
    """Return the text of one metric for each server. rows holds the scored, failed or empty cell of each server."""
    return [_metric_cell(rows, server, metric) for server in rows]


def _metric_cell(rows, server, metric):
    row = rows[server]
    if row.get("status") == "failed":
        counts = row["explicit_errors"]
        return "failed with its level" if failed_with_level(row) else (
            f"failed ({counts['errors']:,} of {counts['requests']:,}, {percent(counts['rate'])})")
    withheld = [other for other in rows if other != server and lead_within_error_bound(metric, row, rows[other])]
    if not withheld:
        return row.get(metric)
    return f"{row[metric]} (bounded {row['error_bound'][metric]:.1f}, no lead over {', '.join(withheld)})"


def lead_within_error_bound(metric, row, other):
    """Return whether a row leads the other one only until its clients' explicit errors are charged."""
    values = row.get(metric), other.get(metric)
    return (metric in row.get("error_bound", {}) and None not in values and leads(metric, values, NEAR_TIE_THRESHOLD)
            and not lead_survives(metric, (row["error_bound"][metric], other[metric])))


def scored_cells(results):
    for server, tests in results.items():
        for test, scenarios in tests.items():
            for scenario, metrics in scenarios.items():
                yield server, test, scenario, metrics


def _errors_of_scored_rows(results):
    """List the errors of each scored row, those of its whole level, and the scores that remain after charging them."""
    rows = defaultdict(list)
    for server, test, scenario, metrics in scored_cells(results):
        level = metrics.get("level_errors", {})
        if metrics.get("explicit_errors", {}).get("errors") or level.get("errors"):
            rows[f"{test}/{scenario}"].append(
                f"{server} {describe_counts(metrics['explicit_errors'])}"
                + (f", its whole level {describe_counts(level)}" if level else "") + _describe_bound(metrics))
    return [f"- `{name}`: {'; '.join(servers)}" for name, servers in sorted(rows.items())]


def _describe_bound(metrics):
    if "error_bound" not in metrics:
        return ""
    return " (bounded to " + ", ".join(
        f"{metrics['error_bound'][name]:.1f} {'req/s' if name == 'rps' else name + ' ms'}" for name in BOUNDED_METRICS) + ")"


def disclosure_lines(results, failed_cells):
    lines = []
    if failed_cells:
        rows = invalid_rows(results, failed_cells)
        lines += ["## Rows Over the Explicit Error Budget", "",
                  "The listed server failed the row. The other servers keep their measurements, without a lead over it.", "",
                  describe_responsibility(rows), ""]
        lines += [f"- `{cell['test']}/{cell['scenario']}`: {cell['server']} failed, {'; '.join(cell['reasons'])}"
                  for cell in failed_cells] + [""]
    if disclosed := _errors_of_scored_rows(results):
        lines += ["## Explicit Errors in Scored Rows", "",
                  ("Throughput and latency count successful requests only. Counts are totals over all runs. The bounded values "
                  "charge each error the longest latency of the clients behind the row. A lead that does not survive "
                  "them is marked in the tables and has no winner."), "", *disclosed, ""]
    return lines
