"""Fail-closed validity checks shared by reports, resume, and release gates."""

import argparse
import hashlib
import json
import math
from pathlib import Path

from error_budget import budget_failure, error_counts, is_count

EXIT_STATUS_DIRECTORY = "k6-status"
MEASURED_TAGS = {"query_type", "bbox_size", "concurrency", "tile_level", "page_depth", "variant"}


def measured_tags(tags):
    return tags.get("phase") != "warmup" and bool(MEASURED_TAGS.intersection(tags))


def configured_scenarios(path):
    metadata_path = Path(path).parent / "benchmark-metadata.json"
    if not metadata_path.exists():
        return set()
    metadata = json.loads(metadata_path.read_text())
    test = Path(path).name.split("-", 1)[1].rsplit("-run", 1)[0]
    entry = metadata.get("tests", {}).get(test, {})
    if test == "concurrent":
        return {frozenset({("concurrency", str(level)), ("workload", str(workload))})
                for level in entry.get("concurrent_levels", [])
                for workload in entry.get("concurrent_workloads", [])}
    tag = {"attribute-filter": "query_type", "wfs-filtered": "query_type",
           "wms-filtered": "query_type", "mixed-read-write": "query_type",
           "rbac-rls": "query_type", "pagination": "page_depth",
           "wmts": "tile_level", "mvt-tiles": "tile_level",
           "geoservices-query-diagnostics": "variant"}.get(test, "bbox_size")
    return {frozenset({("query_type" if test == "wfs-getfeature" and scenario == "base" else tag,
                        str(scenario))}) for scenario in entry.get("selected_scenarios", [])}


def rate_value(metric):
    if not isinstance(metric, dict):
        return None
    value = metric.get("value", metric.get("rate"))
    if isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 1:
        return float(value)
    return None


def split_metric(name):
    """Return a metric's base name and its tags."""
    if "{" not in name or not name.endswith("}"):
        return name, {}
    base, suffix = name.split("{", 1)
    return base, dict(part.split(":", 1) for part in suffix[:-1].split(",") if ":" in part)


def classifies_errors(metrics):
    return "explicit_errors" in metrics


def _samples(metric):
    """Return a k6 rate's true samples and all samples."""
    values = [metric.get(field) if isinstance(metric, dict) else None for field in ("passes", "fails")]
    if not all(map(is_count, values)):
        raise ValueError("invalid rate samples")
    return values[0], sum(values)


def unfinished_requests(metrics, suffix=""):
    """Count the requests that started and never got an outcome."""
    started = metrics.get("requests_started" + suffix)
    count = started.get("count") if isinstance(started, dict) else None
    _, outcomes = _samples(metrics.get("explicit_errors" + suffix))
    if not is_count(count) or count < outcomes:
        raise ValueError("invalid started request count")
    return count - outcomes


def _zero_error_failures(metrics):
    """Without classified errors, any failure can be a wrong answer."""
    failures = []
    checks = metrics.get("checks", {})
    if rate_value(checks) != 1 or checks.get("fails", 0) != 0:
        failures.append("missing or failed response checks")
    for name in ("errors", "http_req_failed"):
        value = rate_value(metrics.get(name))
        if value is None:
            failures.append(f"missing or invalid {name} rate")
        elif value > 0:
            failures.append(f"{name}={value:.3%}")
    return failures


def answer_failures(metrics):
    """Return why a summary does not show zero wrong answers in every phase and one class for every error."""
    if not classifies_errors(metrics):
        return _zero_error_failures(metrics)
    try:
        failed, outcomes = _samples(metrics.get("errors"))
        explicit = _samples(metrics.get("explicit_errors"))
        wrong = _samples(metrics.get("wrong_answers"))
        http_failed, _ = _samples(metrics.get("http_req_failed"))
        checks_failed = _samples(metrics.get("checks"))
        unfinished = unfinished_requests(metrics)
    except (TypeError, ValueError):
        return ["missing or invalid outcome counts"]
    failures = []
    if wrong[0]:
        failures.append(f"wrong answers: {wrong[0]} of {wrong[1]}")
    if (not outcomes or explicit[1] != outcomes or wrong[1] != outcomes or failed != explicit[0] + wrong[0]
            or http_failed > failed + unfinished):
        failures.append("unclassified errors")
    if not checks_failed[1] or (checks_failed[0] != checks_failed[1]) != bool(failed):
        failures.append("missing or failed response checks")
    return failures


def _incomplete_rows(metrics):
    failures = []
    for name in metrics if classifies_errors(metrics) else ():
        base, tags = split_metric(name)
        if base == "http_reqs" and measured_tags(tags):
            failures.extend(_row_outcome_failures(metrics, name.removeprefix("http_reqs"), tags))
    return failures


def _row_outcome_failures(metrics, suffix, tags):
    label = dict(sorted(tags.items()))
    try:
        failed, outcomes = _samples(metrics.get("errors" + suffix))
        explicit = _samples(metrics.get("explicit_errors" + suffix))
        wrong = _samples(metrics.get("wrong_answers" + suffix))
        completed = metrics["http_reqs" + suffix]["count"]
        started = outcomes + unfinished_requests(metrics, suffix)
    except (KeyError, TypeError, ValueError):
        return [f"missing outcome counts: {label}"]
    timeout = metrics.get("request_timeout_ms", {}).get("max")
    if started > outcomes and not (isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0):
        return [f"missing timeout of an unfinished request: {label}"]
    if client_pool_suffix(metrics, tags) is None:
        return [f"missing outcome counts of all clients: {label}"]
    if (not outcomes <= completed <= started or {explicit[1], wrong[1]} != {outcomes}
            or failed != explicit[0] + wrong[0]):
        return [f"incomplete outcome counts: {label}"]
    fields = ("med", "p(95)", "p(99)", *(("avg", "max") if failed or started > outcomes else ()))
    latency = metrics.get("successful_duration" + suffix, {})
    if failed < outcomes and not all(isinstance(latency.get(field), (int, float)) and math.isfinite(latency[field])
                                     and latency[field] >= 0 for field in fields):
        return [f"missing successful latency: {label}"]
    return []


def measured_error_counts(metrics, suffix):
    """Count every request that started in the measurement window, wherever it ended."""
    errors, outcomes = _samples(metrics.get("explicit_errors" + suffix))
    unfinished = unfinished_requests(metrics, suffix)
    return error_counts(errors + unfinished, outcomes + unfinished)


def longest_request(metrics, suffix):
    """Return the longest latency of a row. A request that never completed can have held its client until its timeout."""
    longest = metrics["http_req_duration" + suffix]["max"]
    return max(longest, metrics["request_timeout_ms"]["max"]) if unfinished_requests(metrics, suffix) else longest


def client_pool_suffix(metrics, tags):
    """Return the suffix of the row that covers all clients of this one. The workloads of a level share its clients."""
    pool = {key: str(value) for key, value in tags.items() if key != "workload"}
    return next((name.removeprefix("explicit_errors") for name in metrics
                 if split_metric(name) == ("explicit_errors", pool)), None)


def scored_successes(metrics, suffix):
    """Count the successes behind the request rate. Raster rates leave out responses that ended in the drain."""
    counts = measured_error_counts(metrics, suffix)
    successes = counts["requests"] - counts["errors"]
    if "raster_drain" + suffix in metrics:
        drained, _ = _samples(metrics["raster_drain" + suffix])
        successes -= drained - metrics["raster_drain_errors" + suffix]["count"]
    return successes


def budget_failures(data):
    """Return the measured rows of a valid summary that exceed the explicit-error budget."""
    metrics = data["metrics"]
    failures = []
    for name in metrics if classifies_errors(metrics) else ():
        base, tags = split_metric(name)
        if base == "explicit_errors" and measured_tags(tags):
            reason = budget_failure(measured_error_counts(metrics, name.removeprefix(base)))
            if reason:
                failures.append(f"{reason}: {dict(sorted(tags.items()))}")
    return failures


def validation_failures(data, expected_scenarios=()):
    """Require traffic and complete rows, and no wrong answer in any phase, including warmup.

    A file that does not classify its errors must have none.
    """
    metrics = data.get("metrics", {}) if isinstance(data, dict) else {}
    if not isinstance(metrics, dict):
        return ["invalid metrics object"]
    malformed = [f"invalid metric object: {name}" for name, metric in metrics.items()
                 if not isinstance(metric, dict)]
    if malformed:
        return malformed
    failures = []
    count = metrics.get("http_reqs", {}).get("count", 0)
    if not isinstance(count, (int, float)) or not math.isfinite(count) or count <= 0:
        failures.append("no completed requests")
    failures.extend(answer_failures(metrics) + _incomplete_rows(metrics))
    for name, metric in metrics.items():
        if name == "http_req_duration" or name.startswith("http_req_duration{"):
            for field in ("min", "med", "p(95)", "p(99)", "max"):
                value = metric.get(field)
                if value is not None and (
                    not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
                ):
                    failures.append(f"invalid timing {name}.{field}={value}")
    measured = {}
    for name, metric in metrics.items():
        base, tags = split_metric(name)
        if base not in {"http_reqs", "http_req_duration", "errors"} or not measured_tags(tags):
            continue
        measured.setdefault(frozenset(tags.items()), {})[base] = metric
    for tags in set(measured) | set(expected_scenarios):
        pair = measured.get(tags, {})
        count = pair.get("http_reqs", {}).get("count", 0)
        duration = pair.get("http_req_duration", {})
        if not (isinstance(count, (int, float)) and math.isfinite(count) and count > 0
                and all(isinstance(duration.get(field), (int, float))
                        and math.isfinite(duration[field]) and duration[field] >= 0
                        for field in ("med", "p(95)", "p(99)"))):
            failures.append(f"missing or incomplete measured scenario: {dict(sorted(tags))}")
        if {"concurrency", "workload"} <= dict(tags).keys():
            errors = pair.get("errors", {})
            observations = [errors.get(field) for field in ("passes", "fails")]
            if not (all(isinstance(value, (int, float)) and math.isfinite(value)
                        and value >= 0 for value in observations)
                    and sum(observations) == count and count > 0):
                failures.append(f"missing or incomplete workload error samples: {dict(sorted(tags))}")
            elif not classifies_errors(metrics) and (rate_value(errors) != 0 or errors["passes"] != 0):
                # k6 Rate passes count true samples: here true means a failed request.
                failures.append(f"failed workload response checks: {dict(sorted(tags))}")
    if not measured:
        failures.append("no measured-phase request and duration metrics")
    return failures


def point_stream_failures(contents, expected_scenarios=()):
    """Validate all point samples, including warmup, without retaining them."""
    seen = set()
    requests = 0
    measured_requests = 0
    measured_durations = 0
    scenario_requests = set()
    scenario_durations = set()
    workload_requests = {}
    workload_errors = {}
    for line in contents.splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if not isinstance(entry, dict) or entry.get("type") not in {"Metric", "Point"}:
            return ["invalid point-stream record"]
        if entry["type"] == "Metric":
            continue
        name = entry.get("metric")
        data = entry.get("data")
        if not isinstance(name, str) or not isinstance(data, dict):
            return ["invalid point-stream metric"]
        if not isinstance(data.get("tags", {}), dict):
            return ["invalid point-stream tags"]
        measured = measured_tags(data.get("tags", {}))
        value = data.get("value")
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return [f"invalid point value: {name}"]
        seen.add(name)
        if name == "http_reqs":
            if value < 0:
                return ["invalid request count"]
            requests += value
            if measured:
                measured_requests += value
        elif name == "checks" and value != 1:
            return ["failed response checks"]
        elif name in {"errors", "http_req_failed"} and value != 0:
            return [f"{name}: failed requests"]
        elif name == "http_req_duration" and value < 0:
            return ["invalid timing http_req_duration"]
        if name == "http_req_duration" and measured:
            measured_durations += 1
        if measured:
            tags = data.get("tags", {})
            scenario = frozenset((key, str(value)) for key, value in tags.items()
                                 if key in MEASURED_TAGS or key == "workload")
            if {"concurrency", "workload"} <= dict(scenario).keys():
                if name == "http_reqs":
                    workload_requests[scenario] = workload_requests.get(scenario, 0) + value
                elif name == "errors":
                    workload_errors[scenario] = workload_errors.get(scenario, 0) + 1
            if name == "http_reqs" and value > 0:
                scenario_requests.add(scenario)
            elif name == "http_req_duration":
                scenario_durations.add(scenario)
    failures = [f"missing point metric: {name}" for name in
                ("checks", "errors", "http_req_failed", "http_req_duration") if name not in seen]
    if requests <= 0:
        failures.append("no completed requests")
    if measured_requests <= 0 or measured_durations == 0:
        failures.append("no measured-phase request and duration points")
    for scenario in set(expected_scenarios) | scenario_requests | scenario_durations:
        if not any(scenario <= tags for tags in scenario_requests) or not any(
            scenario <= tags for tags in scenario_durations
        ):
            failures.append(f"missing or incomplete measured scenario: {dict(sorted(scenario))}")
    for scenario in workload_requests.keys() | workload_errors.keys():
        if workload_errors.get(scenario, 0) != workload_requests.get(scenario, 0):
            failures.append(f"missing or incomplete workload error samples: {dict(sorted(scenario))}")
    return failures


def file_failures(path, allow_point_stream=False):
    """Return every reason to reject a file as a whole, including rows over the error budget."""
    failures = integrity_failures(path, allow_point_stream)
    if failures:
        return failures
    try:
        data = json.loads(Path(path).read_text())
    except json.JSONDecodeError:
        return []
    return budget_failures(data)


def _exit_status_path(path):
    return Path(path).parent / EXIT_STATUS_DIRECTORY / Path(path).name


def record_exit_status(path, status):
    """Keep the exit code of k6 beside the summary it wrote. An aborted run can leave a complete-looking summary."""
    receipt = _exit_status_path(path)
    receipt.parent.mkdir(exist_ok=True)
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None
    receipt.write_text(json.dumps({"k6_status": status, "summary_sha256": digest}) + "\n")


def exit_status(path):
    """Return the recorded exit code of the run that wrote this summary, or None."""
    try:
        receipt = json.loads(_exit_status_path(path).read_text())
        if receipt["summary_sha256"] == hashlib.sha256(Path(path).read_bytes()).hexdigest():
            return receipt["k6_status"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _exit_status_failures(path, data):
    """Accept only exit code 0. Code 99 is a wrong answer or a leak, and any other code is a run cut short."""
    if not isinstance(data, dict) or not classifies_errors(data.get("metrics") or {}):
        return []
    status = exit_status(path)
    if status is None:
        return ["missing k6 exit status"]
    return [] if type(status) is int and status == 0 else [f"k6 exited with status {status}"]


def integrity_failures(path, allow_point_stream=False):
    """Return why a file is not a complete measurement without wrong answers."""
    try:
        contents = Path(path).read_text()
        expected = configured_scenarios(path)
        try:
            data = json.loads(contents)
        except json.JSONDecodeError:
            if allow_point_stream:
                return point_stream_failures(contents, expected)
            return ["invalid summary: expected a summary-export JSON object"]
        return validation_failures(data, expected) + _exit_status_failures(path, data)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return [f"invalid summary: {exc}"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--record-exit-status", type=int, metavar="CODE",
                        help="store the exit code of k6 beside each summary before checking it")
    args = parser.parse_args()
    failed = False
    for path in args.paths:
        if args.record_exit_status is not None:
            record_exit_status(path, args.record_exit_status)
        reasons = integrity_failures(path)
        if reasons:
            failed = True
            print(f"INVALID {Path(path).name}: {'; '.join(reasons)}")
    raise SystemExit(1 if failed else 0)
