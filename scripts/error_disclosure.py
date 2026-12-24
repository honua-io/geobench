"""Attribute every row over the explicit-error budget and disclose every explicit error.

A cell is one server's measurement of one row. A server over the budget fails its
own cell. Every other server keeps its measurement, and only the comparisons with
the failed cell are invalid.
"""

from collections import Counter, defaultdict
from itertools import combinations

from error_budget import (
    budget_failure,
    combine_counts,
    describe_counts,
    is_error_counts,
)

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
        level = "concurrent", scenario.removeprefix(WORKLOAD_PREFIX).split(":")[0]
        if scenario.startswith(WORKLOAD_PREFIX) and level in reasons:
            reasons["concurrent", scenario] = reasons[level]
    return reasons


def counts_by_run(runs):
    return {run: metrics["explicit_errors"] for run, metrics in sorted(runs.items()) if "explicit_errors" in metrics}


def take_failed_cells(runs_by_server):
    """Remove the cells over the budget from the scored runs and return them with their counts."""
    failed = []
    for server, tests in runs_by_server.items():
        for (test, scenario), reasons in sorted(_over_budget(tests).items()):
            counts = counts_by_run(tests[test].pop(scenario))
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


def _scored_cells(results):
    for server, tests in results.items():
        for test, scenarios in tests.items():
            for scenario, metrics in scenarios.items():
                yield server, test, scenario, metrics


def _errors_of_scored_rows(results):
    rows = defaultdict(dict)
    for server, test, scenario, metrics in _scored_cells(results):
        if metrics.get("explicit_errors", {}).get("errors"):
            rows[f"{test}/{scenario}"][server] = metrics["explicit_errors"]
    return [f"- `{name}`: {describe_servers(counts)}" for name, counts in sorted(rows.items())]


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
                  "Throughput and latency count successful requests only. Counts are totals over all runs.", "", *disclosed, ""]
    return lines


def _cell_problem(cell, runs):
    """Return why the counts of a cell cannot support its status, or None."""
    counts, by_run = cell.get("explicit_errors"), cell.get("explicit_errors_by_run")
    if not is_error_counts(counts):
        return "no explicit error counts"
    if not isinstance(by_run, dict) or set(by_run) != runs or not all(map(is_error_counts, by_run.values())):
        return "no explicit error counts for every run"
    if combine_counts(by_run.values()) != counts:
        return "explicit error counts that differ from its runs"
    return None


def require_error_record(report, source):
    """Refuse a report whose scored rows, failed cells and verdicts do not follow from its counts and exit codes."""
    results, failed, exits = (report.get(key) for key in ("results", "failed_cells", "k6_exit_status"))
    if not isinstance(failed, list) or not isinstance(exits, dict) or "invalid_rows" not in report:
        raise ValueError(f"{source} does not list its failed cells, invalid rows and k6 exit codes")
    runs = {f"run{number}" for number in range(1, (report.get("runs") or 0) + 1)}
    scored = list(_scored_cells(results))
    problems = []
    for server, test, scenario, cell in [*scored, *((c["server"], c["test"], c["scenario"], c) for c in failed)]:
        problem = _cell_problem(cell, runs)
        if not problem and any(exits.get(f"{server}-{test}-{run}.json") != 0 for run in runs):
            problem = "no successful k6 exit for every run"
        if problem:
            problems.append(f"{problem} for {server}/{test}/{scenario}")
    if problems:
        raise ValueError(f"{source} has {', '.join(problems)}")
    over = [f"{server}/{test}/{scenario}" for server, test, scenario, cell in scored
            if any(map(budget_failure, cell["explicit_errors_by_run"].values()))]
    if over:
        raise ValueError(f"{source} scores rows over the explicit error budget: {', '.join(over)}")
    if report["invalid_rows"] != invalid_rows(results, failed):
        raise ValueError(f"{source} lists invalid rows that differ from its failed cells")
