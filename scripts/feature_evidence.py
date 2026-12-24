"""Nonoverlapping measured samples and fail-closed paired campaign reports."""
import json
import math
import os
import statistics
import zlib
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

import gsr_page_gap
from benchmark_config import CACHE_ASSISTED, REMEMBERED_TOTALS_REASON
from error_budget import BUDGET_KEY
from feature_contract import (
    BUDGET,
    CACHE_ASSISTED_PROFILES,
    CONCURRENCY,
    DRAIN_SECONDS,
    MODES,
    fingerprint,
    generator_budget,
)
from feature_error_budget import (
    INVALID_RESPONSES,
    LATENCY_MISMATCH,
    NO_VALID_COMPLETIONS,
    budgeted,
    failed_cells_by_scenario,
    invalid_rows,
    leads_within_error_bound,
    over_budget,
    server_errors,
    summary_of_repetitions,
    tolerate_explicit_errors,
)
from feature_managed_kms import require_managed_source
from feature_markdown import render_feature_report
from feature_runtime import validate_ogc_work_mem
from feature_samples import artifact_matches, load_json, summarize, summarize_phase
from feature_scores import paired_ratios
from feature_sql_evidence import source_trace_options, validate_source_trace
from feature_wms_replay import replay_wms_attempt
from geoserver_logging import require_geoserver_logging

HOST_MEASUREMENT_LOCK = f"/tmp/geobench-feature-campaign-{os.getuid()}.lock"


def _complete_ogc_comparison(manifest, corpus_key):
    fixed = {r["id"] for r in manifest["corpus"]["requests"]}
    scenarios = fixed | {f"mixed:vus:{n}" for n in CONCURRENCY}
    expected = {"mode": "comparison", "protocol": "ogc", "corpus_key": corpus_key, "reuse_fixture": False,
                "servers": ["honua", "geoserver"], "validation_sample_rate": 100,
                "number_matched_policy": "Exact", "compression": "identity", **MODES["comparison"]}
    return (not manifest.get("smoke") and bool(manifest.get("isolated_generator"))
            and len(fixed) == 11 and set(manifest["corpus"]["mixed"]) <= fixed
            and len(manifest["scenarios"]) == len(scenarios) and set(manifest["scenarios"]) == scenarios
            and all(manifest.get(k) == v for k, v in expected.items()))


def record_invalid_windows(manifest):
    """Only a closed-loop, complete, isolated v2 OGC comparison may retain failed windows."""
    if "record_invalid_windows" not in manifest:
        return False
    if manifest["record_invalid_windows"] is not True or not _complete_ogc_comparison(manifest, "v2"):
        raise ValueError("Recording invalid windows requires the complete isolated v2 OGC comparison")
    return True


BALANCED_DESIGN = "within-fixture-rotation-v1"
MIXED_VALIDATION_DESIGN = "paired-slot-rotation-v1"


def balanced_calibration(manifest):
    """Older archived campaigns used independent local and remote fixtures."""
    if "calibration_design" not in manifest:
        return False
    recording = record_invalid_windows(manifest)
    v1 = (manifest.get("corpus_key") == "v1" and manifest["corpus"].get("version") == 1
          and "v2_ogc_work_mem_mib" not in manifest and _complete_ogc_comparison(manifest, "v1"))
    if (manifest["calibration_design"] != BALANCED_DESIGN or not (recording or v1)
            or manifest["scenarios"][0] != "mixed:vus:10" or len(manifest["corpus"]["mixed"]) != 10):
        raise ValueError("Unexpected calibration design or workload")
    return True


def rotating_mixed_validation(manifest):
    if "mixed_validation_design" not in manifest:
        return False
    if (manifest["mixed_validation_design"] != MIXED_VALIDATION_DESIGN
            or not record_invalid_windows(manifest) or not balanced_calibration(manifest)):
        raise ValueError("Unexpected mixed validation design")
    return True


def mixed_validation_offset(manifest, scenario, phase, repetition):
    """Both products check the same slots. Legacy campaigns always start at slot zero."""
    if not rotating_mixed_validation(manifest) or phase != "measurement" or not scenario.startswith("mixed:"):
        return None
    if type(repetition) is not int or not 1 <= repetition <= manifest["repetitions"]:
        raise ValueError("Invalid mixed validation repetition")
    # Ten weighted slots, five pairs. Even short runs vary which filters are checked.
    return 2 * (repetition - 1)


def completed_attempt(attempt, manifest):
    return (attempt.get("status") == "passed" or
            (attempt.get("status") == "invalid_measurements" and record_invalid_windows(manifest)))


def summarize_window(path, manifest, contract, scenario, phase, *, repetition=None):
    """Replay closed-loop feature windows. Only v2 OGC can retain failed windows."""
    recording = record_invalid_windows(manifest)
    gsr = manifest.get("protocol") == "gsr"
    profiles = {("ogc", "v1"), ("gsr", "v1"), ("gsr", "v2")}
    if not recording and ((manifest.get("protocol"), manifest.get("corpus_key")) not in profiles
                          or manifest.get("validation_sample_rate") != 100 or len(manifest["corpus"]["mixed"]) != 10):
        raise ValueError("Unexpected feature window configuration")
    if scenario not in manifest["scenarios"] or phase not in ("warmup", "measurement"):
        raise ValueError("Unscheduled window")
    name = f"{scenario}-{phase}"
    fixed = {r["id"] for r in manifest["corpus"]["requests"]}
    ids = fixed | {"ordering-desc"}
    checks = [{**r, "failure": None} for r in contract]
    metadata = ("undefined", "number") if gsr else ("number",)
    if (len(checks) != len(ids) or {r["id"] for r in checks} != ids
            or any(r["returned"] != r["expected"] or r["encoding"] != "identity"
                   or r["countMetadata"] not in metadata for r in checks)
            or (gsr and any(type(r["returned"]) is not int or type(r["expected"]) is not int for r in checks))
            or fingerprint(load_json(path / f"{name}-preflight.json")) != fingerprint(checks)):
        raise ValueError(f"{name}: failed or missing mandatory semantic preflight")
    base = load_json(path / "preflight-input.json")
    exact_count = manifest["protocol"] == "ogc"
    mixed = scenario.startswith("mixed:")
    selected = set(manifest["corpus"]["mixed"]) if mixed else {scenario}
    expected = {**base, "scenario": scenario.split(":")[0], "phase": phase, "duration": manifest[phase],
                "vus": int(scenario.split(":")[2]) if mixed else 10, "validation_sample_rate": 100,
                "rate": None}
    if recording:
        expected["record_invalid_windows"] = True
    offset = mixed_validation_offset(manifest, scenario, phase, repetition)
    if offset is not None:
        expected["mixed_validation_offset"] = offset
    if (base["drain"] != DRAIN_SECONDS or base["compression"] != "identity" or base["protocol"] != manifest["protocol"]
            or "mixed_validation_offset" in base
            or base["require_exact_count"] is not exact_count or base["mixed"] != manifest["corpus"]["mixed"]
            or {r["id"] for r in base["requests"]} != fixed
            or [r["id"] for r in base["preflight_requests"]] != ["ordering-desc"]
            or fingerprint(load_json(path / f"{name}-input.json")) != fingerprint(expected)):
        raise ValueError(f"{name}: input differs from preflight or schedule")
    slots = manifest["corpus"]["mixed"] if mixed else [scenario]
    row = summarize(path / f"{name}.jsonl", manifest[phase], phase, window_requests=selected, verify_feature_http=gsr,
                    optional_feature_http=recording, validation_offset=offset,
                    validation_slots=slots if not recording or balanced_calibration(manifest) else None)
    row = tolerate_explicit_errors(row, manifest, phase)
    counts = row["counts"]
    if phase == "measurement" and not over_budget(row) and not selected <= set(row["requests"]):
        row["failures"].append("missing measured corpus requests")
    if (not counts.get("started") or counts["cancelled"] or counts.get("dropped")
            or counts.get("unknown") or counts.get("clock_anomalies")):
        raise ValueError(f"{name}: incomplete, inconsistent or unsafe window")
    if not recording and row["failures"]:
        raise ValueError(f"{name}: invalid {manifest['protocol'].upper()} window: {row['failures']}")
    if not recording and not gsr:
        # The archived v1 OGC campaign predates transfer and exit receipts.
        return row
    status = load_json(path / f"{name}-status.json")
    # k6 exit 99 is the threshold on wrong answers, never a setup or process failure.
    # Campaigns from before the budget set it on every invalid response.
    expected_status = 99 if (row["wrong_answers"] if budgeted(manifest) else counts.get("invalid")) else 0
    allowed = {NO_VALID_COMPLETIONS, INVALID_RESPONSES, LATENCY_MISMATCH, "missing measured corpus requests"}
    if (type(status.get("k6_status")) is not int or status["k6_status"] != expected_status
            or set(row["failures"]) - allowed
            or not artifact_matches(path / f"{name}.jsonl", status.get("points_sha256"))
            or bool(row["failures"]) != bool(expected_status)):
        raise ValueError(f"{name}: incomplete, inconsistent or unsafe window")
    return row


def replay_recorded_attempt(directory, manifest, attempt):
    path = Path(directory) / attempt["id"]
    contract = attempt["response_contract"]
    checks = [{**r, "failure": None} for r in contract]
    required = {"preflight-input.json", "pressure-probe-input.json"}
    suffixes = [".jsonl", "-input.json", "-preflight.json"]
    recording = record_invalid_windows(manifest)
    if recording or manifest.get("protocol") == "gsr":
        suffixes.append("-status.json")
    if not recording:
        probe = dict(load_json(path / "preflight-input.json"), duration=6, vus=10, validation_sample_rate=100)
        if fingerprint(load_json(path / "pressure-probe-input.json")) != fingerprint(probe):
            raise ValueError("pressure-probe: input differs from preflight or schedule")
    for name in ("preflight", "pressure-probe"):
        required.add(f"{name}-preflight.json")
        if fingerprint(load_json(path / f"{name}-preflight.json")) != fingerprint(checks):
            raise ValueError(f"{name}: invalid shared preflight")
    for name in ("pressure-probe", "bottlenecks"):
        proof = load_json(path / f"{name}.json")
        pressure = proof["max_database_pressure"]
        if (proof["failures"] or not proof["samples"]
                or max(pressure["source_sessions"], pressure["source_active"]) > BUDGET["source_connections"]):
            raise ValueError(f"{name}: missing or invalid shared pressure evidence")
    invalid = {}
    for scenario in manifest["scenarios"]:
        row = {}
        for phase in ("warmup", "measurement"):
            required.update(f"{scenario}-{phase}{suffix}" for suffix in suffixes)
            raw = summarize_window(path, manifest, contract, scenario, phase, repetition=attempt.get("repetition"))
            if raw["failures"]:
                invalid.setdefault(scenario, []).append(
                    f"{attempt['id']} {phase}: {raw['counts']['invalid']} invalid responses")
            if phase == "warmup":
                row["warmup"] = raw
            else:
                vus = int(scenario.split(":")[2]) if scenario.startswith("mixed:") else 10
                row.update(raw, offered_rate=None, offered_iterations=None, vus=vus)
        if attempt["rows"][scenario] != row:
            raise ValueError(f"{scenario}: mismatched raw scenario")
    if (not {f"{attempt['id']}/{name}" for name in required} <= set(attempt["artifact_sha256"])
            or attempt["status"] != ("invalid_measurements" if invalid else "passed")):
        raise ValueError("Missing per-window hashes or inconsistent attempt status")
    return invalid


def calibration_sample_failures(row):
    try:
        path = Path(row["raw_points"])
        if not artifact_matches(path, row["sha256"]):
            return ["calibration artifact hash mismatch"]
        seconds = row["measurement_seconds"]
        if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            return ["invalid calibration measurement window"]
        actual = summarize(path, seconds)
        if actual["counts"].get("clock_anomalies", 0):
            return ["clock anomalies in calibration raw samples"]
        if actual["failures"] or not math.isclose(actual["throughput"], row["throughput"], rel_tol=1e-6) or not math.isclose(actual["latency_ms"]["p95"], row["p95"], rel_tol=1e-6):
            return ["calibration values do not match valid raw samples"]
    except (KeyError, OSError, EOFError, zlib.error, ValueError, TypeError):
        return ["missing or malformed calibration raw evidence"]
    return []


def calibration_failures(evidence, binding):
    if not isinstance(evidence, dict) or evidence.get("binding") != binding:
        return ["missing calibration bound to this configuration, images, workload, dataset and harness"]
    reasons = []
    if not evidence.get("local_generator_identity") or not evidence.get("isolated_generator_identity") or evidence.get("isolated_generator_identity") == evidence.get("local_generator_identity"):
        reasons.append("missing separate isolated load-generator identity")
    for key in ("observer_off", "observer_on", "isolated_generator"):
        rows = evidence.get(key, [])
        if len(rows) < 3 or any(not all(isinstance(r.get(k), (int, float)) and
                math.isfinite(r[k]) and r[k] > 0 for k in ("throughput", "p95")) for r in rows):
            reasons.append(f"missing/invalid calibration samples: {key}")
    if reasons:
        return reasons
    for key in ("observer_off", "observer_on", "isolated_generator"):
        for row in evidence[key]:
            reasons.extend(calibration_sample_failures(row))
        if len({row.get("sha256") for row in evidence[key]}) != len(evidence[key]):
            reasons.append(f"duplicate calibration artifacts: {key}")
    all_hashes = [row.get("sha256") for key in ("observer_off", "observer_on", "isolated_generator") for row in evidence[key]]
    if len(all_hashes) != len(set(all_hashes)):
        reasons.append("calibration treatments reuse the same raw artifacts")
    if reasons:
        return reasons
    for metric in ("throughput", "p95"):
        baseline = statistics.median(row[metric] for row in evidence["isolated_generator"])
        for key in ("observer_off", "observer_on"):
            actual = statistics.median(row[metric] for row in evidence[key])
            if abs(actual / baseline - 1) > .05 + 1e-9:
                reasons.append(f"local setup unsuitable: {key} {metric} varies by more than 5%")
        off = statistics.median(row[metric] for row in evidence["observer_off"])
        on = statistics.median(row[metric] for row in evidence["observer_on"])
        if abs(on / off - 1) > .05 + 1e-9:
            reasons.append(f"observer overhead exceeds 5%: {metric}")
    return reasons


def verify_ogc_database(directory, manifest, attempt):
    """Bind a control or measurement to its own hashed database and launch command."""
    prefix = attempt["id"]
    folder = Path(directory) / prefix
    # Both replay paths check every supplied digest. Require the exact local keys too.
    hashes = attempt.get("artifact_sha256", {})
    if (Path(prefix).name != prefix or prefix in {"", ".."} or folder.is_symlink()
            or f"{prefix}/database.json" not in hashes or (folder / "database.json").is_symlink()):
        raise ValueError("Missing attempt-local database.json receipt")
    database = load_json(folder / "database.json")
    if not isinstance(database, dict):
        raise TypeError("Invalid database.json receipt")
    validate_ogc_work_mem(manifest, database)
    if f"{prefix}/compose.json" not in hashes or (folder / "compose.json").is_symlink():
        raise ValueError("Missing attempt-local compose.json receipt")
    server = attempt["server"]
    service = f"postgis-{server}"
    expected = manifest["effective_compose"][server]["services"][service]["command"]
    actual = load_json(folder / "compose.json")["services"][service]["command"]
    if actual != expected:
        raise ValueError("PostgreSQL command differs from the campaign profile")
    if fingerprint(database) != attempt.get("database_fingerprint"):
        raise ValueError("Database fingerprint differs from database.json")
    return database


def geoserver_logging_failures(directory, attempt):
    """Verify arm-local values and digests even on independent replay of a saved report."""
    if attempt["server"] != "geoserver":
        return []
    failures = []
    root = Path(directory).resolve()
    for when in ("before", "after"):
        key = f"{attempt['id']}/geoserver-logging-{when}.json"
        path = root / key
        try:
            if (key not in attempt.get("artifact_sha256", {}) or path.parent.parent != root
                    or path.parent.is_symlink() or path.is_symlink()):
                raise ValueError("missing attempt-local receipt")
            if not artifact_matches(path, attempt["artifact_sha256"][key]):
                raise ValueError("receipt digest mismatch")
            require_geoserver_logging(load_json(path))
        except (OSError, ValueError, TypeError) as exc:
            failures.append(f"{attempt['id']}: invalid GeoServer logging {when}: {exc}")
    return failures


REPLAY_ERRORS = (OSError, ValueError, KeyError, TypeError)
REQUIRED_ARTIFACTS = {"runtime.json", "database.json", "oracle.json", "source-query.log", "source-query.json",
                      "pressure-probe.json", "telemetry.jsonl", "bottlenecks.json"}
REPLAYED_FIELDS = ("counts", "requests", "throughput", "latency_ms", "http_req_duration_ms", "explicit_errors",
                   "errors_before_drain", "error_bound", "wrong_answers", "latency_sum_ms", "longest_ms")


def artifact_integrity_failures(directory, hashes):
    if not hashes:
        return ["missing artifact integrity receipt"]
    root = Path(directory).resolve()
    failures = []
    for relative, expected_hash in hashes.items():
        path = (Path(directory) / relative).resolve()
        if not path.is_relative_to(root) or not artifact_matches(path, expected_hash):
            failures.append(f"missing or modified evidence {relative}")
    return failures


def uses_ogc_database(manifest):
    return "v2_ogc_work_mem_mib" in manifest or (
        manifest.get("protocol") == "ogc" and manifest.get("corpus_key") == "v2")


def require_managed_kms(path, manifest, attempt):
    if any(f"{attempt['id']}/{name}" not in attempt["artifact_sha256"] for name in ("managed-source.json", "runtime.json")):
        raise ValueError("missing managed KMS evidence digest")
    require_managed_source(load_json(path / "managed-source.json"))
    if load_json(path / "runtime.json")["honua"]["managed_kms"] != manifest["managed_kms"]:
        raise ValueError("provider binding drift")


def setup_failures(directory, manifest, attempt):
    """Check the database and the key provider that the attempt recorded."""
    failures = []
    if uses_ogc_database(manifest):
        try:
            verify_ogc_database(directory, manifest, attempt)
        except REPLAY_ERRORS as exc:
            failures.append(f"invalid OGC database evidence: {exc}")
    if attempt["server"] == "honua" and manifest.get("managed_kms"):
        try:
            require_managed_kms(Path(directory) / attempt["id"], manifest, attempt)
        except REPLAY_ERRORS:
            failures.append("missing or invalid managed KMS evidence")
    return failures


def artifact_set_failures(manifest, attempt):
    required = set(REQUIRED_ARTIFACTS)
    if attempt["server"] == "honua" and manifest.get("managed_kms"):
        required.add("managed-source.json")
    if attempt["server"] == "geoserver":
        required.update({"plugins.json", "effective-store.json"})
    required.update(f"{scenario}-{phase}{suffix}" for scenario in manifest["scenarios"]
                    for phase in ("warmup", "measurement") for suffix in (".jsonl", "-input.json", "-preflight.json"))
    if required <= {Path(name).name for name in attempt.get("artifact_sha256", {})}:
        return []
    return ["missing required runtime/semantic/measurement artifacts"]


def describe_source_plans(receipt):
    """Say what the source-query log shows, and what it cannot show."""
    shapes = []
    if "source_plans" in receipt:
        shapes.append(f"{receipt['source_plans']} source-table plans, "
                      f"{receipt['parallel_source_plans']} with parallel workers")
    if receipt.get("bounded_count_probes"):
        shapes.append(f"{receipt['bounded_count_probes']} GeoServer bounded gt_limited_ count probes")
    if receipt.get("count_capable_queries"):
        shapes.append(f"{receipt['count_capable_queries']} Honua exact-total statements "
                      "may reuse a session total, the log does not show which scanned the source "
                      f"({receipt['remembered_total_stores']} totals stored)")
    if "aggregate_skipping_count_queries" in receipt:
        shapes.append(f"{receipt['aggregate_skipping_count_queries']} Honua exact totals scanned every row "
                      "but skipped the aggregate for most, "
                      f"{receipt['count_capable_aggregate_skipping_queries']} more may instead reuse a session total")
    if "count_plan_probes" in receipt:
        shapes.append(f"{receipt['count_plan_probes']} Honua count plan probes and "
                      f"{receipt['count_index_lookups']} index lookups, which read no features")
    return shapes


def check_source_queries(path, manifest, server):
    """Return the failures and the plan descriptions of the source-query log."""
    failures, shapes = [], []
    try:
        receipt = load_json(path / "source-query.json")
        profile = manifest.get("honua_profile", "baseline") if server == "honua" else None
        if validate_source_trace((path / "source-query.log").read_text(), profile,
                                 **source_trace_options(manifest)) != receipt:
            failures.append("source-query evidence mismatch")
        shapes = describe_source_plans(receipt)
    except ValueError as exc:
        failures.append(f"missing or invalid executed source-query evidence: {exc}")
    except (OSError, KeyError, TypeError) as exc:
        # File errors name a path on this host.
        failures.append(f"missing or invalid executed source-query evidence: {type(exc).__name__}")
    return failures, shapes


def raw_scenario_failures(path, manifest, scenario, row):
    """Summarize the raw samples again. They must give the recorded row."""
    failures = []
    try:
        raw = summarize_phase(path / f"{scenario}-measurement.jsonl", manifest, scenario, "measurement")
        fields = REPLAYED_FIELDS
        if "full_validation_counts" in raw:
            warm = summarize_phase(path / f"{scenario}-warmup.jsonl", manifest, scenario, "warmup")
            if warm["failures"] or warm != row.get("warmup"):
                failures.append(f"invalid or mismatched warmup {scenario}")
            if not over_budget(raw) and not set(manifest["corpus"]["mixed"]) <= set(raw["requests"]):
                raw["failures"].append("missing measured corpus requests")
            fields += ("full_validation_counts", "missing_full_validation", "failures")
        if raw["failures"] or any(raw.get(field) != row.get(field) for field in fields):
            failures.append(f"invalid or mismatched raw scenario {scenario}")
    except REPLAY_ERRORS:
        failures.append(f"malformed raw scenario {scenario}")
    return failures


def check_windows(directory, manifest, replay_windows, attempt):
    """Return the failures of the attempt, and those that only invalidate one scenario."""
    replay_wms = manifest.get("protocol") == "wms" and manifest.get("mode") == "comparison"
    if not (replay_windows or replay_wms):
        path = Path(directory) / attempt["id"]
        return [failure for scenario, row in attempt.get("rows", {}).items()
                for failure in raw_scenario_failures(path, manifest, scenario, row)], {}
    try:
        if replay_wms:
            replay_wms_attempt(directory, manifest, attempt)
            return [], {}
        return [], {scenario: list(reasons) for scenario, reasons in
                    replay_recorded_attempt(directory, manifest, attempt).items()}
    except (*REPLAY_ERRORS, IndexError, AttributeError, EOFError, zlib.error) as exc:
        return [f"invalid window evidence: {exc}"], {}


def _check_attempt(directory, manifest, replay_windows, attempt):
    """Replay one archived attempt without modifying the report or its inputs."""
    def named(reasons):
        return [f"attempt {attempt['id']}: {reason}" for reason in reasons]

    failures = named(artifact_integrity_failures(directory, attempt.get("artifact_sha256", {})))
    shapes, invalid_scenarios = [], {}
    if completed_attempt(attempt, manifest):
        failures += named(setup_failures(directory, manifest, attempt))
        failures += geoserver_logging_failures(directory, attempt)
        failures += named(artifact_set_failures(manifest, attempt))
        query_failures, shapes = check_source_queries(Path(directory) / attempt["id"], manifest, attempt["server"])
        window_failures, invalid_scenarios = check_windows(directory, manifest, replay_windows, attempt)
        failures += named(query_failures + window_failures)
    else:
        failures += named([attempt.get("error", attempt.get("status"))])
    failures.extend(attempt.get("fairness_failures", []))
    if set(attempt.get("rows", {})) != set(manifest["scenarios"]):
        failures += named(["missing scenarios"])
    return failures, [f"{attempt['id']}: {shape}" for shape in shapes], invalid_scenarios


def unsupported_requests(directory, manifest, attempts):
    """List requests with paired evidence of ignored page parameters. The campaign stays failed.

    An attempt with any failure of its own cannot establish a gap in the other server.
    """
    if manifest.get("protocol") != "gsr":
        return []
    limit = manifest["corpus"]["limit"]
    result = []
    for geoserver in (a for a in attempts if a["server"] == "geoserver"):
        honua = next((a for a in attempts if a["server"] == "honua" and a["repetition"] == geoserver["repetition"]), None)
        path = Path(directory) / geoserver["id"]
        if honua is None or honua["status"] != "passed":
            continue
        try:
            passed = {row["id"] for row in load_json(Path(directory) / honua["id"] / "preflight-preflight.json")
                      if row["failure"] is None}
            config = load_json(path / "preflight-input.json")
            requests = {r["id"]: r for r in config["requests"] + config["preflight_requests"]}
            values = load_json(path / config["expected_file"]) if "expected_file" in config else None
            found = {}
            for row in load_json(path / "preflight-preflight.json"):
                request = requests[row["id"]]
                answer = request["expected"] if values is None else values[request["expected_index"]]
                ignored = gsr_page_gap.ignored_parameters(request, row, answer, limit)
                if row["failure"] and row["id"] in passed and ignored:
                    found[row["id"]] = ignored
            if found:
                version = load_json(path / "plugins.json")["versions"]["gs-gsr"]
                result.extend({"repetition": geoserver["repetition"], "server": "geoserver",
                               "reason": gsr_page_gap.reason(version, names), "requests": requests}
                              for names, requests in gsr_page_gap.by_parameters(found, found.get).items())
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue  # Incomplete evidence stays in the ordinary failures.
    return result


def report(directory, manifest, attempts, *, write=True, replay_workers=1, verify_v1_ogc=False):
    if not 1 <= replay_workers <= 10:
        raise ValueError("replay_workers must be between 1 and 10")
    failures = []
    plan_shapes = []
    recording = record_invalid_windows(manifest)
    rotating = rotating_mixed_validation(manifest)
    if ("v2_ogc_work_mem_mib" in manifest and manifest["mode"] == "comparison"
            and not balanced_calibration(manifest)):
        raise ValueError("Tuned OGC work_mem requires balanced calibration")
    invalid_scenarios = defaultdict(list)
    expected = {(rep, server) for rep in range(1, manifest["repetitions"] + 1)
                for server in manifest["servers"]}
    keys = [(a["repetition"], a["server"]) for a in attempts]
    if len(keys) != len(set(keys)):
        failures.append("duplicate attempts for a scheduled repetition; retries cannot replace failures")
    actual = {(a["repetition"], a["server"]) for a in attempts if completed_attempt(a, manifest)}
    if expected != actual:
        failures.append("missing or failed scheduled repetitions")
    # Preserve diagnostic and open-loop campaign support. The matched GSR
    # comparisons use isolated, identity-encoded, closed-loop traffic.
    replay_gsr = (manifest.get("protocol") == "gsr" and manifest["mode"] == "comparison"
                  and bool(manifest.get("isolated_generator")) and manifest.get("compression") == "identity"
                  and manifest.get("validation_sample_rate") == 100
                  and not any(s.startswith("mixed:rate:") for s in manifest["scenarios"]))
    check = partial(_check_attempt, directory, manifest, recording or verify_v1_ogc or replay_gsr)
    if replay_workers == 1 or len(attempts) < 2:
        outcomes = map(check, attempts)
    else:
        # Map preserves attempt order, including when multiple attempts fail.
        with ProcessPoolExecutor(max_workers=min(replay_workers, len(attempts))) as pool:
            outcomes = list(pool.map(check, attempts))
    for errors, shapes, invalid in outcomes:
        failures.extend(errors)
        plan_shapes.extend(shapes)
        for scenario, reasons in invalid.items():
            invalid_scenarios[scenario].extend(reasons)
    failed_cells = failed_cells_by_scenario(manifest, attempts)
    invalid_pairs = invalid_rows(failed_cells, attempts)
    if all(set(failed_cells.get(scenario, {})) == set(manifest["servers"]) for scenario in manifest["scenarios"]):
        failures.append("every scenario of every server exceeds the explicit error budget")
    by_scenario = defaultdict(dict)
    pairs = []
    within_error_bound = {}
    for scenario in manifest["scenarios"]:
        if rotating and not failures and scenario.startswith("mixed:"):
            # Count only successful responses completed inside the measured windows.
            # Warmup, drain and the other server cannot fill a coverage gap.
            for server in (s for s in manifest["servers"] if s not in failed_cells.get(scenario, {})):
                missing = set(manifest["corpus"]["mixed"])
                for attempt in attempts:
                    if attempt["server"] == server:
                        missing.difference_update(attempt["rows"][scenario]["full_validation_counts"])
                if missing:
                    invalid_scenarios[scenario].append(
                        f"{server}: missing full validation during measurement for {', '.join(sorted(missing))}")
        if recording and (failures or scenario in invalid_scenarios):
            continue
        for server in manifest["servers"]:
            if server in failed_cells.get(scenario, {}):
                by_scenario[scenario][server] = failed_cells[scenario][server]
                continue
            rows = [{"repetition": a["repetition"], **a["rows"][scenario]} for a in attempts
                    if completed_attempt(a, manifest) and a["server"] == server and scenario in a.get("rows", {})]
            by_scenario[scenario][server] = {"repetitions": rows, "summary_of_repetitions": summary_of_repetitions(rows)}
            if budgeted(manifest):
                by_scenario[scenario][server]["explicit_errors"] = server_errors(
                    ({"server": server}, row) for row in rows).get(server)
        if scenario in failed_cells:
            continue
        measured = {server: data["repetitions"] for server, data in by_scenario[scenario].items()}
        if set(measured) == {"honua", "geoserver"} and all(measured.values()) and (
                metrics := leads_within_error_bound(measured)):
            within_error_bound[scenario] = metrics
        pairs.extend(paired_ratios(scenario, measured))
    # Require matching DB content/index/settings fingerprints and count contracts across products.
    evidence = [a for a in attempts if completed_attempt(a, manifest)]
    for key in ("database_fingerprint", "response_contract"):
        values = {json.dumps(a.get(key), sort_keys=True) for a in evidence}
        if len(values) != 1 or not evidence or any(not a.get(key) for a in evidence):
            failures.append(f"missing or incompatible {key}")
    publication_failures = list(failures)
    if any(row.get("counts", {}).get("clock_anomalies", 0) for a in attempts for row in a.get("rows", {}).values()):
        publication_failures.append("negative wall-clock HTTP timings observed; local clock is unsuitable for publication")
    if manifest["mode"] == "comparison" and any(manifest.get(k) != v for k, v in MODES["comparison"].items()):
        publication_failures.append("comparison timing/repetition contract was changed")
    if manifest["mode"] != "comparison":
        publication_failures.append("diagnostic mode is not publication evidence")
    publication_failures.extend(calibration_failures(manifest.get("calibration"), manifest["binding"]))
    if recording:
        accounted = not publication_failures
        if not accounted:
            by_scenario.clear()
            pairs.clear()
        for scenario, reasons in invalid_scenarios.items():
            reason = f"{scenario}: " + "; ".join(reasons)
            failures.append(reason)
            publication_failures.append(reason)
    dataset = manifest["corpus"]["dataset"] if manifest.get("corpus_key") == "v2" else "100K points only"
    result = {"valid": not failures, "publishable": not publication_failures, "failures": failures,
              "publication_failures": publication_failures, "dataset": dataset,
              "server_database_budget": manifest.get("budget", BUDGET),
              "generator_budget": manifest.get("generator_budget", generator_budget()),
              "profile": manifest["profile"], "attempts": attempts, "scenarios": by_scenario, "paired_ratios": pairs}
    if manifest.get("honua_profile") in CACHE_ASSISTED_PROFILES:
        # Archived reports must still equal their replay, so only this tier is spelled out.
        for row in (result, *(server for servers in by_scenario.values() for server in servers.values()), *pairs):
            row.update(cache_tier=CACHE_ASSISTED, cache_tier_reason=REMEMBERED_TOTALS_REASON)
    if "v2_ogc_work_mem_mib" in manifest:
        result["v2_ogc_work_mem_mib"] = manifest["v2_ogc_work_mem_mib"]
    if budgeted(manifest):
        result.update({BUDGET_KEY: manifest[BUDGET_KEY], "query_plan_shapes": plan_shapes, "invalid_rows": invalid_pairs,
                       "leads_within_error_bound": within_error_bound})
    if recording:
        result.update(accounted=accounted, invalid_scenarios=dict(invalid_scenarios))
    unsupported = unsupported_requests(directory, manifest, attempts)
    if unsupported:
        result["unsupported_requests"] = unsupported
    if not write:
        return result
    directory = Path(directory)
    (directory / "report.json").write_text(json.dumps(result, indent=2) + "\n")
    (directory / "report.md").write_text(
        render_feature_report(manifest, {**result, "query_plan_shapes": plan_shapes}))
    return result
