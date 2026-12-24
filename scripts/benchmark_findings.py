"""Collect what the runs of a standard series say about explicit errors and rendered maps."""

from collections import defaultdict

from error_budget import combine_counts, describe_counts
from error_disclosure import scored_cells
from k6_results import classifies_errors, measured_error_counts


class BenchmarkFindings:
    """Hold the over-budget servers, error counts and map samples of one run of both servers.

    A cell is named like the cells of the suite, benchmark-<track>/<scenario>.
    """

    def __init__(self):
        self.map_samples = defaultdict(dict)
        self.unsupported = defaultdict(set)
        self.failures = defaultdict(lambda: defaultdict(list))
        self.counts = defaultdict(lambda: defaultdict(list))

    def add_report(self, results, failed_cells):
        """Record the error counts of every cell and the reasons of each failed one."""
        failed = [(cell["server"], cell["test"], cell["scenario"], cell) for cell in failed_cells]
        for server, test, scenario, cell in [*scored_cells(results), *failed]:
            name = f"benchmark-{test}/{scenario}"
            if "explicit_errors" in cell:
                self.counts[name][server].append(cell["explicit_errors"])
            self.failures[name][server].extend(cell.get("reasons", []))

    def add_missing_samples(self, run, missing):
        """Fail each scenario of a run in which an explicit error took the place of a sampled answer."""
        errors = describe_counts(measured_error_counts(run.summary["metrics"], ""))
        for scenario in missing.scenarios:
            self.failures[f"{run.job['id']}/{scenario}"][run.server].append(
                f"its {run.track} sample check needs every sampled answer, but explicit errors replaced "
                f"{missing.measured.get(scenario, 0)} timed and {missing.warmup.get(scenario, 0)} warmup samples "
                f"(the run had {errors})")

    def failed_servers(self, name):
        return {server: reasons for server, reasons in self.failures.get(name, {}).items() if reasons}


def errors_explain(missing, metrics, suffixes):
    """Return whether every absent sample can be an explicit error of its own scenario and phase.

    suffixes maps each scenario of the run to the tag of its k6 metrics.
    """
    if not classifies_errors(metrics):
        return False
    measured = {scenario: measured_error_counts(metrics, suffix)["errors"] for scenario, suffix in suffixes.items()}
    in_warmup = measured_error_counts(metrics, "")["errors"] - sum(measured.values())
    return (sum(missing.warmup.values()) <= in_warmup
            and all(absent <= measured[scenario] for scenario, absent in missing.measured.items()))


def series_verdicts(runs):
    """Return the invalid cells of a series. runs lists the findings of each repetition in order.

    One failed repetition fails the cell of that server, as in a feature campaign.
    """
    verdicts = {}
    for name in sorted({name for findings in runs for name in findings.failures}):
        reasons = defaultdict(list)
        numbered = enumerate((run for run in runs if name in run.failures), 1)
        for pair, findings in numbered:
            for server, found in findings.failed_servers(name).items():
                reasons[server].extend(f"pair {pair}: {server} {reason}" for reason in found)
        if reasons:
            counts = {server: [value for findings in runs for value in findings.counts[name][server]]
                      for server in sorted({server for findings in runs for server in findings.counts[name]})}
            verdicts[name] = {"verdict": "invalid", "responsible": sorted(reasons),
                              "reasons": [reason for server in sorted(reasons) for reason in reasons[server]],
                              "explicit_errors": {server: combine_counts(values) for server, values in counts.items() if values}}
    return verdicts
