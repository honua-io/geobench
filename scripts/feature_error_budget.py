"""Apply the explicit-error budget to feature campaign windows and scenarios."""

import math
from collections import defaultdict
from statistics import median

from error_bound import NEAR_TIE_THRESHOLD, QUANTILES, lead_survives, leads
from error_budget import (
    BUDGET_KEY,
    budget_failure,
    combine_counts,
    error_counts,
    is_error_counts,
    require_current_budget,
)
from error_disclosure import (
    describe_responsibility,
    describe_servers,
    pair_verdicts,
)

INVALID_RESPONSES = "invalid responses or cancelled requests"
LATENCY_MISMATCH = "completion/latency evidence mismatch"
NO_VALID_COMPLETIONS = "no valid completions within the measurement window"
UNCLASSIFIED = "missing explicit error classification"
SCORED_METRICS = ("throughput", *QUANTILES)


def budgeted(manifest):
    """Campaigns from before the budget tolerate no failed response."""
    if BUDGET_KEY not in manifest:
        return False
    require_current_budget(manifest, "campaign")
    return True


class ErrorClasses:
    """Collect the class of every failed response in one k6 stream."""

    def __init__(self):
        self.explicit = defaultdict(int)
        self.samples = defaultdict(int)
        self.wrong = 0

    def add(self, metric, value, tags):
        if metric == "feature_wrong_answer":
            if value and tags.get("valid") != "false":
                raise ValueError("Invalid wrong-answer counter")
            self.wrong += value
        elif metric == "feature_explicit_error":
            if value not in (0, 1) or (value and tags.get("valid") != "false"):
                raise ValueError("Invalid explicit error counter")
            self.explicit[tags.get("phase", "unknown")] += value
            self.samples[tags.get("phase", "unknown")] += 1

    def summary(self, counts, phase):
        """Return the outcome counts, or nothing for a stream without classes.

        Every request of a stream started in its phase, so an error in the drain counts too.
        """
        if not self.samples and not self.wrong:
            return {}
        if (sum(self.samples.values()) != counts["completed"] or self.samples[phase] != counts[phase]
                or sum(self.explicit.values()) + self.wrong != counts["invalid"]):
            raise ValueError("Inconsistent error classes")
        return {"wrong_answers": self.wrong, "errors_before_drain": self.explicit[phase],
                "explicit_errors": error_counts(sum(self.explicit.values()), counts["completed"])}


def tolerate_explicit_errors(row, manifest, phase):
    """Drop the failures that explicit errors alone explain. A wrong answer stays fatal."""
    if not budgeted(manifest):
        return row
    if "explicit_errors" not in row:
        row["failures"].append(UNCLASSIFIED)
        return row
    counts, errors = row["counts"], row["errors_before_drain"]
    explained = set()
    if not row["wrong_answers"] and not counts["cancelled"]:
        explained.add(INVALID_RESPONSES)
        if counts.get(phase, 0) == sum(row["requests"].values()) + errors:
            explained.add(LATENCY_MISMATCH)
        if over_budget(row):
            explained.add(NO_VALID_COMPLETIONS)
    row["failures"] = [failure for failure in row["failures"] if failure not in explained]
    return row


def over_budget(row):
    return budget_failure(row["explicit_errors"]) if "explicit_errors" in row else None


def _failed_cells(rows):
    """Return the failed cell of each server that exceeds the budget in any repetition of a scenario."""
    counts, cells = server_errors(rows), {}
    for attempt, row in rows:
        if reason := over_budget(row):
            cell = cells.setdefault(attempt["server"], {
                "status": "failed", "reasons": [], "explicit_errors": counts[attempt["server"]]})
            cell["reasons"].append(f"repetition {attempt['repetition']}: {reason}")
    return cells


def failed_cells_by_scenario(manifest, attempts):
    """Return the failed cells of each scenario by server."""
    cells = {}
    for scenario in manifest["scenarios"] if budgeted(manifest) else ():
        if found := _failed_cells(_scenario_rows(scenario, attempts)):
            cells[scenario] = found
    return cells


def _scenario_rows(scenario, attempts):
    return [(attempt, attempt.get("rows", {}).get(scenario, {})) for attempt in attempts]


def invalid_rows(failed, attempts):
    """Return the invalid pair of each scenario with a failed cell, with the servers responsible for it."""
    return [{"scenario": scenario, **verdict} for scenario, cells in failed.items()
            for verdict in pair_verdicts(
                {server: counts for server, counts in server_errors(_scenario_rows(scenario, attempts)).items()
                 if server not in cells}, cells)]


def server_errors(rows):
    """Total the measured errors of each server from (attempt, row) pairs."""
    counts = defaultdict(list)
    for attempt, row in rows:
        if "explicit_errors" in row:
            counts[attempt["server"]].append(row["explicit_errors"])
    return {server: combine_counts(values) for server, values in counts.items()}


def leads_within_error_bound(rows):
    """Return the metrics in which a server leads only because its own errors were cheap.

    rows holds the measurements of one or more repetitions for each of two servers.
    """
    found = []
    for metric in SCORED_METRICS if any(map(_charged, rows.values())) else ():
        plain = {server: median(_score(row)[metric] for row in values) for server, values in rows.items()}
        first, second = plain
        leader, other = (first, second) if leads(metric, (plain[first], plain[second])) else (second, first)
        bounded = median(row.get("error_bound", _score(row))[metric] for row in rows[leader])
        if (_charged(rows[leader]) and leads(metric, (plain[leader], plain[other]), NEAR_TIE_THRESHOLD)
                and not lead_survives(metric, (bounded, plain[other]))):
            found.append(metric)
    return found


def _charged(repetitions):
    return any("error_bound" in row for row in repetitions)


def _score(row):
    return {"throughput": row["throughput"], **row["latency_ms"]}


def _spread(values):
    return {"median": median(values), "min": min(values), "max": max(values)}


def summary_of_repetitions(rows):
    """Return the median and range of each metric over the repetitions of one server."""
    summary = {metric: _spread([_score(row)[metric] for row in rows]) for metric in SCORED_METRICS if rows}
    if rows and all(row.get("http_req_duration_ms") for row in rows):
        summary.update({f"http_req_duration_{metric}": _spread([row["http_req_duration_ms"][metric] for row in rows])
                        for metric in QUANTILES})
    return summary


def _has_worse_bound(row):
    """Return whether a row with errors has a finite bound that is nowhere better than its plain score."""
    bound, plain = row.get("error_bound"), _score(row)
    return isinstance(bound, dict) and all(
        isinstance(bound.get(name), (int, float)) and math.isfinite(bound[name])
        and not leads(name, (bound[name], plain[name])) for name in SCORED_METRICS)


def _has_finite_score(row):
    latencies = row.get("latency_ms")
    return isinstance(latencies, dict) and all(
        isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
        for value in (row.get("throughput"), *map(latencies.get, QUANTILES)))


def _cell_problem(cell, repetitions):
    """Return why a server's counts cannot support the status of its cell, or None."""
    if not is_error_counts(cell.get("explicit_errors")):
        return "no explicit error counts"
    if cell.get("status") == "failed":
        return None
    counts = [row.get("explicit_errors") for row in cell.get("repetitions", [])]
    if len(counts) != repetitions or not all(map(is_error_counts, counts)) or combine_counts(counts) != cell["explicit_errors"]:
        return "no matching explicit error counts for every repetition"
    if any(map(budget_failure, counts)):
        return "a score over the explicit error budget"
    if not all(map(_has_finite_score, cell["repetitions"])):
        return "no finite score for every repetition"
    if any(row["explicit_errors"]["errors"] and not _has_worse_bound(row) for row in cell["repetitions"]):
        return "explicit errors but no error bound at or below its score"
    if cell.get("summary_of_repetitions") != summary_of_repetitions(cell["repetitions"]):
        return "a summary that differs from its repetitions"
    return None


def _displayed_problems(report):
    """Name every scored cell whose repetitions are not the measured rows of the attempts."""
    return [f"{server}/{name}" for name, servers in report["scenarios"].items() for server, cell in servers.items()
            if cell.get("status") != "failed" and cell["repetitions"] != [
                {"repetition": attempt["repetition"], **attempt["rows"][name]} for attempt in report["attempts"]
                if attempt["server"] == server and name in attempt.get("rows", {})]]


def require_feature_error_record(campaign, report):
    """Refuse a feature report whose cells and verdicts do not follow from the counts of its attempts."""
    problems = [f"{problem} for {server}/{name}" for name, servers in report["scenarios"].items()
                for server in campaign["servers"]
                if (problem := _cell_problem(servers.get(server, {}), campaign["repetitions"]))]
    if problems:
        raise ValueError(f"report.json has {', '.join(problems)}")
    if differing := _displayed_problems(report):
        raise ValueError(f"report.json shows repetitions that differ from its attempts for {', '.join(differing)}")
    failed = failed_cells_by_scenario(campaign, report["attempts"])
    listed = {name: cells for name, servers in report["scenarios"].items()
              if (cells := {server: cell for server, cell in servers.items() if cell.get("status") == "failed"})}
    if listed != failed or report["invalid_rows"] != invalid_rows(failed, report["attempts"]):
        raise ValueError("report.json lists failed cells or invalid rows that differ from its attempts")
    if report.get("leads_within_error_bound", {}) != _all_leads_within_error_bound(report["scenarios"]):
        raise ValueError("report.json lists leads within the error bound that differ from its rows")


def _all_leads_within_error_bound(scenarios):
    scored = {name: {server: cell["repetitions"] for server, cell in servers.items()} for name, servers in scenarios.items()
              if len(servers) == 2 and all("repetitions" in cell for cell in servers.values())}
    return {name: metrics for name, rows in scored.items() if (metrics := leads_within_error_bound(rows))}


def report_lines(scenarios, failed, rows):
    lines = [describe_responsibility(rows), *(
        f"- {server} failed `{name}`: {'; '.join(cell['reasons'])}" for name, cells in failed.items()
        for server, cell in cells.items())] if failed else []
    for name, servers in scenarios.items():
        counts = {server: data["explicit_errors"] for server, data in servers.items() if "repetitions" in data
                  and data.get("explicit_errors")}
        if described := describe_servers(counts):
            lines.append(f"- explicit errors in `{name}`: {described}")
    return ["", "Explicit errors (requests that started in the measured windows):", "", *lines] if lines else []
