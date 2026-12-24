"""Refuse a report whose cells and verdicts do not follow from its own counts, exit codes and schedule."""

from benchmark_config import KNOWN_TRACKS, RASTER_TRACKS, unsupported_reason
from error_budget import combine_counts, is_error_counts
from error_disclosure import (
    WORKLOAD_PREFIX,
    invalid_rows,
    scored_cells,
    take_failed_cells,
)
from identify_tolerance import REPORT_KEY
from run_scores import (
    client_time_problem,
    median_bound,
    median_scores,
    run_bound,
    score_problem,
)

STANDARD_DRAIN_SECONDS = 30


def _cell_key(cell):
    return cell["server"], cell["test"], cell["scenario"]


def _count_problem(cell, runs, name="explicit_errors"):
    counts, by_run = cell.get(name), cell.get(f"{name}_by_run")
    if not is_error_counts(counts):
        return "no explicit error counts"
    if not isinstance(by_run, dict) or set(by_run) != runs or not all(map(is_error_counts, by_run.values())):
        return "no explicit error counts for every run"
    if combine_counts(by_run.values()) != counts:
        return "explicit error counts that differ from its runs"
    return None


def _expected_runs(report):
    return {f"run{number}" for number in range(1, report["runs"] + 1)}


def _level_problem(row, level, runs):
    """Return why a workload does not account for the errors of all clients of its concurrency level, or None."""
    if problem := _count_problem(row, runs, "level_errors"):
        return f"{problem} of its whole level"
    if row["level_errors_by_run"] != level.get("explicit_errors_by_run"):
        return "level error counts that differ from its level"
    longest = [{run: score.get("longest_ms") for run, score in cell.get("score_by_run", {}).items()} for cell in (row, level)]
    return "a longest latency that differs from its level" if longest[0] != longest[1] else None


def _client_milliseconds(entry, test, scenario):
    """Return the time that all clients of a row had, or None for a track that does not record its clients."""
    level = scenario.removeprefix(WORKLOAD_PREFIX).split(":")[0]
    clients = int(level) if test == "concurrent" and level.isdigit() else entry.get("vus")
    drain = entry.get("timeout_seconds", STANDARD_DRAIN_SECONDS)
    return None if clients is None else clients * (entry["scenario_duration_seconds"] + drain) * 1000


def _run_score_problem(row, key, entry):
    """Return why the score of any run does not follow from its counts and the schedule, or None."""
    _, test, scenario = key
    counts, scores = row["explicit_errors_by_run"], row.get("score_by_run")
    if not isinstance(scores, dict) or scores.keys() != counts.keys():
        return "no score for every run"
    for run, score in scores.items():
        successes = counts[run]["requests"] - counts[run]["errors"]
        if problem := score_problem(score, successes, entry.get("scenario_duration_seconds")):
            return problem
        # Only raster rates leave out responses that ended after the window.
        if test not in RASTER_TRACKS and score["scored_requests"] != successes:
            return "fewer scored requests than successes"
        limit = _client_milliseconds(entry, test, scenario)
        if limit is not None and (problem := client_time_problem(score, successes, limit)):
            return problem
    return None


def _headline_problem(row):
    """Derive the medians, the error rate and the bound again from the runs, and name the first that differs."""
    runs = sorted(row["score_by_run"])
    scores, counts = ([row[name][run] for run in runs] for name in ("score_by_run", "explicit_errors_by_run"))
    charged = row.get("level_errors_by_run", row["explicit_errors_by_run"])
    bound = median_bound(scores, [run_bound(score, own, charged[run]) for run, score, own in zip(runs, scores, counts, strict=True)])
    if any(row.get(name) != value for name, value in median_scores(scores).items()):
        return "medians that differ from its runs"
    if row.get("error_rate_pct") != round(100 * row["explicit_errors"]["rate"], 4):
        return "an error rate that differs from its counts"
    return "an error bound that differs from its runs" if row.get("error_bound") != bound else None


def _score_problem(report, key, row):
    """Return why a scored row does not follow from its runs and the errors of all clients behind it, or None."""
    level = _level_of(report["results"], key)
    entry = report["run_metadata"].get("tests", {}).get(key[1], {})
    return (_run_score_problem(row, key, entry)
            or (_level_problem(row, level, _expected_runs(report)) if level is not None else None)
            or _headline_problem(row))


def _level_of(results, key):
    server, test, scenario = key
    if test != "concurrent" or not scenario.startswith(WORKLOAD_PREFIX):
        return None
    return results[server][test].get(scenario.split(":")[1], {})


def _failed_from_counts(cells):
    """Apply the budget again to the counts of every scored and failed cell."""
    runs = {}
    for server, test, scenario, cell in cells:
        runs.setdefault(server, {}).setdefault(test, {})[scenario] = {
            run: {"explicit_errors": counts} for run, counts in cell["explicit_errors_by_run"].items()}
    return take_failed_cells(runs)


def _scheduled_scenarios(test, entry, observed):
    """Return the scenarios that every server had to run. A track without a list must match across servers."""
    if test == "concurrent" and entry.get("concurrent_levels"):
        levels = list(map(str, entry["concurrent_levels"]))
        return {*levels, *(f"{WORKLOAD_PREFIX}{level}:{workload}" for level in levels
                           for workload in entry.get("concurrent_workloads", []))}
    return set(map(str, entry.get("selected_scenarios") or observed))


def unsupported_cells(run_metadata):
    """Return every track that does not run on a server, because of its configuration or of a probe before the load."""
    # An unknown setting counts as enabled, so only an explicit profile can skip the tracks behind it.
    gsr = run_metadata.get("server_tuning", {}).get("geoserver", {}).get("gsr_enabled", True)
    measured = run_metadata.get(REPORT_KEY, {})
    return [{"server": server, "test": test, "reason": reason} for server in run_metadata.get("servers", [])
            for test in run_metadata.get("tests", {}) if test in KNOWN_TRACKS
            and (reason := unsupported_reason(server, test, gsr) or measured.get(server, {}).get(test))]


def _coverage_problems(report, accounted):
    """Name every scheduled cell without a score, a failure or a verified reason."""
    metadata = report["run_metadata"]
    unsupported = {(gap["server"], gap["test"]) for gap in report["unsupported_cells"]}
    problems = []
    for test, entry in metadata.get("tests", {}).items():
        scheduled = _scheduled_scenarios(test, entry, {scenario for _, name, scenario in accounted if name == test})
        for server in metadata.get("servers", []):
            missing = [] if (server, test) in unsupported else sorted(
                scenario for scenario in scheduled if (server, test, scenario) not in accounted)
            problems += [f"no score, failure or recorded reason for {server}/{test}/{scenario}" for scenario in missing]
            if not scheduled:
                problems.append(f"no rows for {server}/{test}")
    return problems


def _cell_problems(report, scored, failed):
    runs = _expected_runs(report)
    exits, problems = report["k6_exit_status"], []
    for server, test, scenario, cell in [*scored, *failed]:
        problem = _count_problem(cell, runs)
        if not problem and any(exits.get(f"{server}-{test}-{run}.json") != 0 for run in runs):
            problem = "no successful k6 exit for every run"
        if problem:
            problems.append(f"{problem} for {server}/{test}/{scenario}")
    return problems


def _score_problems(report, scored):
    return [f"{problem} for {'/'.join(key)}" for *key, row in scored if (problem := _score_problem(report, key, row))]


def _verdict_problems(report, cells):
    """Compare the listed failures and invalid rows with those that follow from the counts."""
    expected, listed = (sorted(rows, key=_cell_key) for rows in (_failed_from_counts(cells), report["failed_cells"]))
    unlisted = sorted({_cell_key(cell) for cell in expected} - {_cell_key(cell) for cell in listed})
    if unlisted:
        return ["scores rows over the explicit error budget: " + ", ".join(map("/".join, unlisted))]
    if expected != listed:
        return ["lists failed cells that do not follow from their explicit error counts"]
    if report["invalid_rows"] != invalid_rows(report["results"], report["failed_cells"]):
        return ["lists invalid rows that differ from its failed cells"]
    if report["unsupported_cells"] != unsupported_cells(report["run_metadata"]):
        return ["lists unsupported cells that differ from its configuration"]
    return []


def require_error_record(report, source):
    """Require a score, a failure or a verified reason for every scheduled cell, each backed by the recorded counts."""
    lists = [report.get(key) for key in ("failed_cells", "invalid_rows", "unsupported_cells")]
    if not all(isinstance(value, list) for value in lists) or not isinstance(report.get("k6_exit_status"), dict):
        raise ValueError(f"{source} does not list its failed, invalid and unsupported cells and its k6 exit codes")
    if type(report.get("runs")) is not int or report["runs"] < 1 or report["runs"] != report["run_metadata"].get("runs"):
        raise ValueError(f"{source} covers {report.get('runs')!r} runs, but {report['run_metadata'].get('runs')!r} were scheduled")
    scored = list(scored_cells(report["results"]))
    failed = [(*_cell_key(cell), cell) for cell in report["failed_cells"]]
    accounted = {key[:3] for key in (*scored, *failed)}
    for problems in (lambda: _cell_problems(report, scored, failed),
                     lambda: _verdict_problems(report, [*scored, *failed]),
                     lambda: _score_problems(report, scored),
                     lambda: _coverage_problems(report, accounted)):
        if found := problems():
            raise ValueError(f"{source}: {'; '.join(found)}")
