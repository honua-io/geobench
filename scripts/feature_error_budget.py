"""Apply the explicit-error budget to feature campaign windows and scenarios."""

from collections import defaultdict

from error_budget import (
    BUDGET_KEY,
    budget_failure,
    combine_counts,
    error_counts,
    require_current_budget,
)
from error_disclosure import describe_servers

INVALID_RESPONSES = "invalid responses or cancelled requests"
LATENCY_MISMATCH = "completion/latency evidence mismatch"
NO_VALID_COMPLETIONS = "no valid completions within the measurement window"
UNCLASSIFIED = "missing explicit error classification"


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
        """Return the counts of the phase, or nothing for a stream without classes."""
        if not self.samples and not self.wrong:
            return {}
        if (sum(self.samples.values()) != counts["completed"] or self.samples[phase] != counts[phase]
                or sum(self.explicit.values()) + self.wrong != counts["invalid"]):
            raise ValueError("Inconsistent error classes")
        return {"wrong_answers": self.wrong, "explicit_errors": error_counts(self.explicit[phase], counts[phase])}


def tolerate_explicit_errors(row, manifest, phase):
    """Drop the failures that explicit errors alone explain. A wrong answer stays fatal."""
    if not budgeted(manifest):
        return row
    if "explicit_errors" not in row:
        row["failures"].append(UNCLASSIFIED)
        return row
    counts, errors = row["counts"], row["explicit_errors"]["errors"]
    explained = set()
    if not row["wrong_answers"] and not counts["cancelled"]:
        explained.add(INVALID_RESPONSES)
        if counts[phase] == sum(row["requests"].values()) + errors:
            explained.add(LATENCY_MISMATCH)
        if errors:
            explained.add(NO_VALID_COMPLETIONS)
    row["failures"] = [failure for failure in row["failures"] if failure not in explained]
    return row


def over_budget(row):
    return budget_failure(row["explicit_errors"]) if "explicit_errors" in row else None


def voided_scenarios(manifest, attempts):
    """Return each scenario in which any measurement of either server exceeds the budget."""
    voided = {}
    for scenario in manifest["scenarios"] if budgeted(manifest) else ():
        rows = [(attempt, attempt.get("rows", {}).get(scenario, {})) for attempt in attempts]
        reasons = [f"{attempt['server']} repetition {attempt['repetition']}: {over_budget(row)}"
                   for attempt, row in rows if over_budget(row)]
        if reasons:
            voided[scenario] = {"reasons": reasons, "explicit_errors": server_errors(rows)}
    return voided


def server_errors(rows):
    """Total the measured errors of each server from (attempt, row) pairs."""
    counts = defaultdict(list)
    for attempt, row in rows:
        if "explicit_errors" in row:
            counts[attempt["server"]].append(row["explicit_errors"])
    return {server: combine_counts(values) for server, values in counts.items()}


def report_lines(scenarios, voided):
    lines = [f"- void for both servers, `{name}`: {'; '.join(row['reasons'])}" for name, row in voided.items()]
    for name, servers in scenarios.items():
        counts = {server: data["explicit_errors"] for server, data in servers.items() if "explicit_errors" in data}
        if described := describe_servers(counts):
            lines.append(f"- explicit errors in `{name}`: {described}")
    return ["", "Explicit errors (measured windows):", *lines] if lines else []
