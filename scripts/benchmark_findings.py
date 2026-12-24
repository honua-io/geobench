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

    def add_rejected_samples(self, run, problem):
        """Fail every scenario of a run whose explicit errors left a hole in the evidence that needs all samples."""
        errors = describe_counts(measured_error_counts(run.summary["metrics"], ""))
        reason = (f"its {run.track} sample check needs a valid answer for every sampled request, "
                  f"but the run had {errors} explicit errors: {str(problem).replace(f'{run.log}: ', '')}")
        for scenario in run.job["scenarios"]:
            self.failures[f"{run.job['id']}/{scenario}"][run.server].append(reason)

    def failed_servers(self, name):
        return {server: reasons for server, reasons in self.failures.get(name, {}).items() if reasons}


def has_explicit_errors(summary):
    """Return whether any request of a run failed openly, in warmup or measurement."""
    return classifies_errors(summary["metrics"]) and measured_error_counts(summary["metrics"], "")["errors"] > 0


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
