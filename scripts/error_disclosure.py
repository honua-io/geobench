"""Void rows that exceed the explicit-error budget and disclose every explicit error."""

from collections import defaultdict

from error_budget import (
    budget_failure,
    combine_counts,
    describe_counts,
    is_error_counts,
)

WORKLOAD_PREFIX = "workload:"


def _over_budget(runs_by_server):
    """Return the reasons per (test, scenario). Each run is its own measurement."""
    reasons = defaultdict(list)
    for server, tests in runs_by_server.items():
        for test, scenarios in tests.items():
            for scenario, runs in scenarios.items():
                for run, metrics in sorted(runs.items()):
                    reason = budget_failure(metrics["explicit_errors"]) if "explicit_errors" in metrics else None
                    if reason:
                        reasons[test, scenario].append(f"{server} {run}: {reason}")
    return reasons


def _include_workloads(reasons, runs_by_server):
    """A voided concurrency level leaves none of its workloads comparable."""
    levels = {scenario: found for (test, scenario), found in reasons.items() if test == "concurrent"}
    for tests in runs_by_server.values():
        for scenario in tests.get("concurrent", {}):
            if scenario.startswith(WORKLOAD_PREFIX) and (scenario.split(":")[1] in levels):
                reasons["concurrent", scenario] = levels[scenario.split(":")[1]]


def void_over_budget_rows(runs_by_server):
    """Remove an over-budget row for every server and return the voided rows."""
    reasons = _over_budget(runs_by_server)
    _include_workloads(reasons, runs_by_server)
    voided = []
    for (test, scenario), found in sorted(reasons.items()):
        counts = {}
        for server, tests in runs_by_server.items():
            runs = tests.get(test, {}).pop(scenario, {})
            if runs:
                counts[server] = combine_counts(metrics["explicit_errors"] for metrics in runs.values()
                                                if "explicit_errors" in metrics)
        voided.append({"test": test, "scenario": scenario, "reasons": found, "explicit_errors": counts})
    return voided


def disclosed_errors(results):
    """Return the scored rows in which any server had an explicit error."""
    rows = defaultdict(dict)
    for server, tests in results.items():
        for test, scenarios in tests.items():
            for scenario, metrics in scenarios.items():
                if "explicit_errors" in metrics:
                    rows[test, scenario][server] = metrics["explicit_errors"]
    return [{"test": test, "scenario": scenario, "explicit_errors": counts}
            for (test, scenario), counts in sorted(rows.items())
            if any(value["errors"] for value in counts.values())]


def describe_servers(counts):
    return "; ".join(f"{server} {describe_counts(value)}" for server, value in counts.items() if value["errors"])


def disclosure_lines(results, voided):
    lines = []
    if voided:
        lines += ["## Rows Voided by the Explicit Error Budget", "",
                  "These rows are void for every server and give no server a lead.", ""]
        lines += [f"- `{row['test']}/{row['scenario']}`: {'; '.join(row['reasons'])}" for row in voided] + [""]
    if disclosed := disclosed_errors(results):
        lines += ["## Explicit Errors in Scored Rows", "",
                  "Throughput and latency count successful requests only. Counts are totals over all runs.", ""]
        lines += [f"- `{row['test']}/{row['scenario']}`: {describe_servers(row['explicit_errors'])}"
                  for row in disclosed] + [""]
    return lines


def rows_without_counts(results):
    return [f"{server}/{test}/{scenario}" for server, tests in results.items() for test, scenarios in tests.items()
            for scenario, metrics in scenarios.items() if not is_error_counts(metrics.get("explicit_errors"))]
