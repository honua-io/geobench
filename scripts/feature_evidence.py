"""Nonoverlapping measured samples and fail-closed paired campaign reports."""
import base64
import gzip
import hashlib
import json
import math
import os
import statistics
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import gsr_page_gap
from benchmark_config import CACHE_ASSISTED, REMEMBERED_TOTALS_REASON
from error_bound import bounded_rate
from error_budget import BUDGET_KEY, describe_counts
from evidence_json import unique_json
from feature_contract import (
    ARRIVAL_RATES,
    BUDGET,
    CACHE_ASSISTED_PROFILES,
    CONCURRENCY,
    DRAIN_SECONDS,
    MODES,
    fingerprint,
    generator_budget,
    request_url,
    validation_sample_rate,
)
from feature_error_budget import (
    INVALID_RESPONSES,
    LATENCY_MISMATCH,
    NO_VALID_COMPLETIONS,
    ErrorClasses,
    budgeted,
    failed_cells_by_scenario,
    invalid_rows,
    leads_within_error_bound,
    over_budget,
    report_lines,
    server_errors,
    tolerate_explicit_errors,
)
from feature_managed_kms import require_managed_source
from feature_runtime import validate_ogc_work_mem
from feature_sql_evidence import source_trace_options, validate_source_trace
from geoserver_logging import require_geoserver_logging

HOST_MEASUREMENT_LOCK = f"/tmp/geobench-feature-campaign-{os.getuid()}.lock"


def distribution(values):
    values = sorted(values)
    if not values:
        return None
    # Nearest-rank quantiles of actual samples, never averages of quantiles.
    return {name: values[max(0, math.ceil(len(values) * quantile) - 1)]
            for name, quantile in (("p50", .50), ("p95", .95), ("p99", .99))}


def open_artifact(path):
    """Receipts hash the original bytes, including when replaying compressed archives."""
    path = Path(path)
    if path.suffix == ".jsonl" and not path.exists():
        archive = path.with_suffix(".jsonl.gz")
        if archive.is_symlink():
            raise ValueError("Expected a regular compressed artifact")
        return gzip.open(archive, "rb")
    return path.open("rb")


def artifact_matches(path, digest):
    try:
        with open_artifact(path) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except (OSError, EOFError, zlib.error, ValueError):
        return False


def point_records(path):
    with open_artifact(path) as stream:
        for line in stream:
            if line.strip():
                yield unique_json(line, "k6 point")


def charged_errors(latencies, charges, duration):
    """Return the throughput and percentiles if each explicit error had taken its charged latency."""
    return {"throughput": bounded_rate(len(latencies) / duration, sum(latencies), sum(charges)),
            **distribution([*latencies, *charges])}


def summarize(path, duration, phase="measurement", *, window_requests=None, validation_slots=None,
              validation_offset=None, wms_sample_rate=None, verify_feature_http=False, optional_feature_http=False):
    counts = Counter()
    latencies = []
    http_durations = []
    longest = 0
    requests = Counter()
    seen = set()
    starts, ends, outcomes, samples = (Counter() for _ in range(4))
    validations = Counter()
    http_samples = Counter()
    http_requests = Counter()
    http_tags_ok = True
    error_classes = ErrorClasses()
    for entry in point_records(path):
        if entry.get("type") != "Point":
            continue
        metric, data = entry["metric"], entry["data"]
        value, tags = data["value"], data.get("tags", {})
        seen.add(metric)
        if (metric == "feature_latency" or metric == "http_req_duration" and tags.get("scenario") == "feature") and (
                type(value) in (int, float) and math.isfinite(value)):
            longest = max(longest, value)
        if not metric.startswith("feature_") and metric != "dropped_iterations":
            if metric.startswith("http_req_") and isinstance(value, (int, float)) and value < 0:
                counts["clock_anomalies"] += 1
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("Invalid sample")
        if (wms_sample_rate is not None or verify_feature_http) and metric.startswith("feature_"):
            if tags.get("scenario") != "feature":
                raise ValueError("Invalid feature metric" if verify_feature_http else "Invalid WMS metric")
            if metric == "feature_http_req_duration":
                http_samples[(tags["request"], tags["phase"], tags["valid"])] += 1
        if window_requests is not None and metric in {"feature_started", "feature_completed", "feature_invalid", "feature_latency"}:
            request, when, valid = tags["request"], tags["phase"], tags.get("valid")
            if (request not in window_requests or when not in (phase, "drain")
                    or (metric != "feature_started" and valid not in ("true", "false"))):
                raise ValueError("Invalid window metric tags")
            if metric == "feature_started":
                if value != 1 or when != phase:
                    raise ValueError("Unexpected request start")
                starts[request] += 1
            elif metric == "feature_completed":
                if value != 1:
                    raise ValueError("Invalid completion counter")
                ends[(request, when, valid)] += 1
            elif metric == "feature_invalid":
                if value != int(valid == "false"):
                    raise ValueError("Invalid semantic counter")
                outcomes[(request, when, valid)] += 1
            else:
                samples[(request, when, valid)] += 1
        error_classes.add(metric, value, tags)
        if metric == "dropped_iterations":
            counts["dropped"] += value
        if metric == "feature_started":
            counts["started"] += value
        if metric == "feature_completed":
            counts["completed"] += value
            counts[tags.get("phase", "unknown")] += value
        if metric == "feature_invalid":
            counts["invalid"] += value
        if metric == "feature_validated_full" and tags.get("phase") == phase:
            counts["validated_full"] += value
        if validation_slots is not None and metric == "feature_validated_full":
            if (value != 1 or tags.get("phase") not in (phase, "drain")
                    or tags.get("valid") not in ("true", "false")):
                raise ValueError("Invalid full validation metric")
            validations[(tags["request"], tags["phase"], tags["valid"])] += 1
        if (metric in ("feature_latency", "feature_http_req_duration")
                and tags.get("phase") == phase and tags.get("valid") == "true"):
            if optional_feature_http and tags.get("scenario") != "feature":
                http_tags_ok = False
            if metric == "feature_latency":
                latencies.append(value)
                requests[tags["request"]] += 1
            else:
                http_durations.append(value)
                if optional_feature_http:
                    request = tags.get("request")
                    if isinstance(request, str) and (window_requests is None or request in window_requests):
                        http_requests[request] += 1
                    else:
                        http_tags_ok = False
    if window_requests is not None:
        completed = Counter()
        for (request, _, _), count in ends.items():
            completed[request] += count
        if (starts != completed or ends != outcomes
                or samples != {k: v for k, v in ends.items() if k[1] == phase}):
            raise ValueError("Inconsistent or undrained window evidence")
        if (wms_sample_rate is not None or verify_feature_http) and http_samples != samples:
            kind = "feature" if verify_feature_http else "WMS"
            raise ValueError(f"Missing or mismatched {kind} HTTP durations")
    if validation_slots is not None:
        # Include drain completions. Sampling uses the iteration at request start.
        n = len(validation_slots)
        total = sum(starts.values())
        cycles, tail = divmod(total, n)
        expected = Counter({key: cycles * count for key, count in Counter(validation_slots).items()})
        expected.update(validation_slots[:tail])
        if wms_sample_rate is None:
            # The final 100-start block may end before its selected slot.
            selected = Counter()
            for block in range((total + 99) // 100):
                slot = (block + (validation_offset or 0)) % n
                if block * 100 + slot < total:
                    selected[validation_slots[slot]] += 1
        else:
            # raster-campaign.js selects (cycle + slot) % sample_rate == 0.
            selected = Counter()
            for slot, request in enumerate(validation_slots):
                count = cycles + int(slot < tail)
                selected[request] += len(range((-slot) % wms_sample_rate, count, wms_sample_rate))
        actual = Counter()
        for (request, _, _), count in validations.items():
            actual[request] += count
        if starts != expected or validations - ends or actual != selected:
            raise ValueError("Request mix or full validation sample differs from schedule")
    counts["cancelled"] = counts["started"] - counts["completed"]
    failures = []
    required = {"feature_started", "feature_completed", "feature_invalid"}
    if counts[phase]:  # A request that ends in the drain has no latency sample.
        required.add("feature_latency")
    if not required <= seen:
        failures.append("missing custom completion/semantic metrics")
    if counts["unknown"]:
        failures.append("unclassified completions")
    if not latencies:
        failures.append(NO_VALID_COMPLETIONS)
    if counts["invalid"] or counts["cancelled"] or counts["cancelled"] < 0:
        failures.append(INVALID_RESPONSES)
    if counts[phase] != len(latencies):
        failures.append(LATENCY_MISMATCH)
    summary = {"counts": dict(counts), "requests": dict(requests), "throughput": len(latencies) / duration,
               "latency_ms": distribution(latencies), "failures": failures,
               **error_classes.summary(counts, phase)}
    errors = summary.get("explicit_errors", {}).get("errors")
    if errors and latencies:
        summary["error_bound"] = charged_errors(latencies, [longest] * errors, duration)
    if validation_offset is not None:
        summary["full_validation_counts"] = {
            request: count for (request, when, valid), count in validations.items()
            if when == phase and valid == "true"
        }
    # OGC v2 allows missing HTTP timings. Only report percentiles for the same valid mix as latency.
    if http_durations and (not optional_feature_http or (http_tags_ok and http_requests == requests)):
        summary["http_req_duration_ms"] = distribution(http_durations)
    return summary


def summarize_phase(path, manifest, scenario, phase):
    """Use the same evidence checks at collection and replay, including for legacy runs."""
    if "diagnostic_mixed_evidence" not in manifest or not scenario.startswith("mixed:vus:"):
        return tolerate_explicit_errors(summarize(path, manifest[phase], phase), manifest, phase)
    slots = manifest["corpus"]["mixed"]
    if (manifest["diagnostic_mixed_evidence"] is not True or manifest.get("smoke") is not True
            or manifest["mode"] != "diagnostic" or manifest["protocol"] != "ogc"
            or manifest["corpus_key"] != "v2" or manifest["validation_sample_rate"] != 100 or len(slots) != 10):
        raise ValueError("Unexpected mixed smoke configuration")
    # A single smoke repetition starts at slot zero. A short phase may legitimately
    # finish before every distinct request receives a full check within the phase.
    row = summarize(path, manifest[phase], phase, window_requests=set(slots), validation_slots=slots,
                    validation_offset=0, optional_feature_http=True)
    row = tolerate_explicit_errors(row, manifest, phase)
    row["missing_full_validation"] = sorted(set(slots) - row["full_validation_counts"].keys())
    return row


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


def _load_json(path):
    return unique_json(path.read_text(encoding="utf-8"), path.name)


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
            or fingerprint(_load_json(path / f"{name}-preflight.json")) != fingerprint(checks)):
        raise ValueError(f"{name}: failed or missing mandatory semantic preflight")
    base = _load_json(path / "preflight-input.json")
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
            or fingerprint(_load_json(path / f"{name}-input.json")) != fingerprint(expected)):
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
    status = _load_json(path / f"{name}-status.json")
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


def replay_wms_attempt(directory, manifest, attempt):
    """Check each isolated WMS invocation against the plan and its generator receipt."""
    prefix = attempt["id"]
    path = Path(directory) / prefix
    hashes = attempt["artifact_sha256"]
    corpus = manifest["corpus"]
    rate = validation_sample_rate(manifest["validation_sample_rate"])
    oracle = _load_json(path / "oracle.json")
    # Docker assigns a fresh port per fixture. The target host, path and query
    # must still be those specified by the plan, even if every input was changed.
    port = urlsplit(oracle["requests"][0]["url"]).port
    if not port or not manifest.get("isolated_generator"):
        raise ValueError("Missing isolated WMS target")
    base = f"http://{manifest['isolated_generator']['sut_host']}:{port}"
    expected = {**corpus, "preflight_requests": [], "requests": [
        {**request, "width": int(request.get("width", corpus.get("width", 256))),
         "height": int(request.get("height", corpus.get("height", 256))),
         "url": request_url(attempt["server"], "wms", request, base, corpus=corpus)}
        for request in corpus["requests"]
    ]}
    if f"{prefix}/oracle.json" not in hashes or fingerprint(oracle) != fingerprint(expected):
        raise ValueError("WMS oracle differs from the scheduled corpus or endpoint")
    contract = attempt["response_contract"]
    if (len(contract) != len(corpus["requests"])
            or any(any(check[key] != request[key] for key in ("id", "operation", "crs"))
                   for check, request in zip(contract, corpus["requests"]))):
        raise ValueError("WMS response contract differs from corpus")

    def check_run(name, config):
        # _check_attempt verifies each indexed hash against the retained bytes,
        # including uncompressed bytes of archived JSONL streams.
        if any(f"{prefix}/{name}{suffix}" not in hashes for suffix in
               ("-input.json", "-preflight.json", ".log", "-status.json", ".jsonl")):
            raise ValueError(f"{name}: missing WMS artifact hash")
        if fingerprint(_load_json(path / f"{name}-input.json")) != fingerprint(config):
            raise ValueError(f"{name}: WMS input differs from schedule")
        status = _load_json(path / f"{name}-status.json")
        if (type(status["k6_status"]) is not int or status["k6_status"] != 0
                or status["points_sha256"] != hashes[f"{prefix}/{name}.jsonl"]):
            raise ValueError(f"{name}: failed WMS run or inconsistent generator digest")
        checks = _load_json(path / f"{name}-preflight.json")
        for check in checks:
            if check["operation"] == "GetMap":
                # The suite independently verifies each renderer's pixels. Only
                # these two fields can vary between successful map preflights.
                png = base64.b64decode(check.pop("png"), validate=True)
                if not png or hashlib.sha256(png).hexdigest() != check.pop("sha256"):
                    raise ValueError(f"{name}: invalid WMS map digest")
        if checks != [{**row, "failure": None} for row in contract]:
            raise ValueError(f"{name}: invalid WMS preflight")

    config = {**expected, "protocol": "wms", "duration": 1, "drain": DRAIN_SECONDS,
              "phase": "warmup", "scenario": corpus["requests"][0]["id"], "vus": 1,
              "validation_sample_rate": 1, "compression": manifest["compression"], "require_exact_count": False}
    check_run("preflight", config)
    config.update(duration=6, vus=10, validation_sample_rate=rate)
    check_run("pressure-probe", {**config, "renderer_passes": 256})
    fixed = {r["id"] for r in corpus["requests"]}
    mixed = {f"mixed:vus:{v}" for v in CONCURRENCY} | {f"mixed:rate:{r}" for r in ARRIVAL_RATES}
    for scenario in manifest["scenarios"]:
        if scenario not in fixed | mixed:
            raise ValueError(f"{scenario}: unknown WMS scenario")
        slots = corpus["mixed"] if scenario in mixed else [scenario]
        vus = int(scenario.split(":")[2]) if scenario.startswith("mixed:vus:") else 10
        offered = int(scenario.split(":")[2]) if scenario.startswith("mixed:rate:") else None
        row = {}
        for phase in ("warmup", "measurement"):
            name = f"{scenario}-{phase}"
            check_run(name, dict(config, scenario=scenario.split(":")[0], phase=phase,
                                 duration=manifest[phase], vus=vus, rate=offered))
            raw = summarize(path / f"{name}.jsonl", manifest[phase], phase, window_requests=set(slots),
                            validation_slots=slots, wms_sample_rate=rate)
            raw = tolerate_explicit_errors(raw, manifest, phase)
            counts = raw["counts"]
            if (raw["failures"] or not counts.get("started") or counts.get("dropped")
                    or counts.get("clock_anomalies")
                    or (not over_budget(raw) and not set(slots) <= set(raw["requests"]))):
                raise ValueError(f"{name}: incomplete or invalid WMS window")
            if phase == "warmup":
                row["warmup"] = raw
            else:
                row.update(raw, vus=vus, offered_rate=offered,
                           offered_iterations=offered * manifest[phase] if offered else None)
        if fingerprint(attempt["rows"][scenario]) != fingerprint(row):
            raise ValueError(f"{scenario}: mismatched raw WMS scenario")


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
        probe = dict(_load_json(path / "preflight-input.json"), duration=6, vus=10, validation_sample_rate=100)
        if fingerprint(_load_json(path / "pressure-probe-input.json")) != fingerprint(probe):
            raise ValueError("pressure-probe: input differs from preflight or schedule")
    for name in ("preflight", "pressure-probe"):
        required.add(f"{name}-preflight.json")
        if fingerprint(_load_json(path / f"{name}-preflight.json")) != fingerprint(checks):
            raise ValueError(f"{name}: invalid shared preflight")
    for name in ("pressure-probe", "bottlenecks"):
        proof = _load_json(path / f"{name}.json")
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
    database = _load_json(folder / "database.json")
    if not isinstance(database, dict):
        raise TypeError("Invalid database.json receipt")
    validate_ogc_work_mem(manifest, database)
    if f"{prefix}/compose.json" not in hashes or (folder / "compose.json").is_symlink():
        raise ValueError("Missing attempt-local compose.json receipt")
    server = attempt["server"]
    service = f"postgis-{server}"
    expected = manifest["effective_compose"][server]["services"][service]["command"]
    actual = _load_json(folder / "compose.json")["services"][service]["command"]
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
            require_geoserver_logging(_load_json(path))
        except (OSError, ValueError, TypeError) as exc:
            failures.append(f"{attempt['id']}: invalid GeoServer logging {when}: {exc}")
    return failures


def _check_attempt(directory, manifest, replay_windows, attempt):
    """Replay one archived attempt without modifying the report or its inputs."""
    failures = []
    plan_shapes = []
    invalid_scenarios = defaultdict(list)
    hashes = attempt.get("artifact_sha256", {})
    if not hashes:
        failures.append(f"attempt {attempt['id']}: missing artifact integrity receipt")
    for relative, expected_hash in hashes.items():
        path = (Path(directory) / relative).resolve()
        if not path.is_relative_to(Path(directory).resolve()) or not artifact_matches(path, expected_hash):
            failures.append(f"attempt {attempt['id']}: missing or modified evidence {relative}")
    if completed_attempt(attempt, manifest):
        required = {"runtime.json", "database.json", "oracle.json", "source-query.log", "source-query.json", "pressure-probe.json", "telemetry.jsonl", "bottlenecks.json"}
        if ("v2_ogc_work_mem_mib" in manifest
                or (manifest.get("protocol") == "ogc" and manifest.get("corpus_key") == "v2")):
            try:
                verify_ogc_database(directory, manifest, attempt)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                failures.append(f"attempt {attempt['id']}: invalid OGC database evidence: {exc}")
        if attempt["server"] == "honua" and manifest.get("managed_kms"):
            required.add("managed-source.json")
            path = Path(directory) / attempt["id"]
            try:
                if any(f"{attempt['id']}/{name}" not in hashes for name in ("managed-source.json", "runtime.json")):
                    raise ValueError("missing managed KMS evidence digest")
                require_managed_source(_load_json(path / "managed-source.json"))
                runtime = _load_json(path / "runtime.json")
                if runtime["honua"]["managed_kms"] != manifest["managed_kms"]:
                    raise ValueError("provider binding drift")
            except (OSError, ValueError, KeyError, TypeError):
                failures.append(f"attempt {attempt['id']}: missing or invalid managed KMS evidence")
        if attempt["server"] == "geoserver":
            required.update({"plugins.json", "effective-store.json"})
            failures.extend(geoserver_logging_failures(directory, attempt))
        for scenario in manifest["scenarios"]:
            for phase in ("warmup", "measurement"):
                required.update({f"{scenario}-{phase}.jsonl", f"{scenario}-{phase}-input.json", f"{scenario}-{phase}-preflight.json"})
        recorded = {Path(name).name for name in hashes}
        if not required <= recorded:
            failures.append(f"attempt {attempt['id']}: missing required runtime/semantic/measurement artifacts")
        try:
            source_receipt = _load_json(Path(directory) / attempt["id"] / "source-query.json")
            profile = manifest.get("honua_profile", "baseline") if attempt["server"] == "honua" else None
            if validate_source_trace((Path(directory) / attempt["id"] / "source-query.log").read_text(), profile,
                                     **source_trace_options(manifest)) != source_receipt:
                failures.append(f"attempt {attempt['id']}: source-query evidence mismatch")
            if "source_plans" in source_receipt:
                plan_shapes.append(f"{attempt['id']}: {source_receipt['source_plans']} source-table plans, "
                                   f"{source_receipt['parallel_source_plans']} with parallel workers")
            if source_receipt.get("bounded_count_probes"):
                plan_shapes.append(f"{attempt['id']}: {source_receipt['bounded_count_probes']} GeoServer bounded gt_limited_ count probes")
            if source_receipt.get("count_capable_queries"):
                plan_shapes.append(f"{attempt['id']}: {source_receipt['count_capable_queries']} Honua exact-total statements "
                                   "may reuse a session total, the log does not show which scanned the source "
                                   f"({source_receipt['remembered_total_stores']} totals stored)")
            if "aggregate_skipping_count_queries" in source_receipt:
                plan_shapes.append(f"{attempt['id']}: {source_receipt['aggregate_skipping_count_queries']} Honua exact totals scanned every row "
                                   "but skipped the aggregate for most, "
                                   f"{source_receipt['count_capable_aggregate_skipping_queries']} more may instead reuse a session total")
            if "count_plan_probes" in source_receipt:
                plan_shapes.append(f"{attempt['id']}: {source_receipt['count_plan_probes']} Honua count plan probes and "
                                   f"{source_receipt['count_index_lookups']} index lookups, which read no features")
        except ValueError as exc:
            failures.append(f"attempt {attempt['id']}: missing or invalid executed source-query evidence: {exc}")
        except (OSError, KeyError, TypeError) as exc:
            # File errors name a path on this host.
            failures.append(f"attempt {attempt['id']}: missing or invalid executed source-query evidence: {type(exc).__name__}")
        replay_wms = manifest.get("protocol") == "wms" and manifest.get("mode") == "comparison"
        if replay_windows or replay_wms:
            try:
                if replay_wms:
                    replay_wms_attempt(directory, manifest, attempt)
                else:
                    for scenario, reasons in replay_recorded_attempt(directory, manifest, attempt).items():
                        invalid_scenarios[scenario].extend(reasons)
            except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, EOFError, zlib.error) as exc:
                failures.append(f"attempt {attempt['id']}: invalid window evidence: {exc}")
        else:
            for scenario, row in attempt.get("rows", {}).items():
                try:
                    path = Path(directory) / attempt["id"]
                    raw = summarize_phase(path / f"{scenario}-measurement.jsonl", manifest, scenario, "measurement")
                    keys = ("counts", "requests", "throughput", "latency_ms", "http_req_duration_ms",
                            "explicit_errors", "errors_before_drain", "error_bound", "wrong_answers")
                    if "full_validation_counts" in raw:
                        warm = summarize_phase(path / f"{scenario}-warmup.jsonl", manifest, scenario, "warmup")
                        if warm["failures"] or warm != row.get("warmup"):
                            failures.append(f"attempt {attempt['id']}: invalid or mismatched warmup {scenario}")
                        if not over_budget(raw) and not set(manifest["corpus"]["mixed"]) <= set(raw["requests"]):
                            raw["failures"].append("missing measured corpus requests")
                        keys += ("full_validation_counts", "missing_full_validation", "failures")
                    if raw["failures"] or any(raw.get(key) != row.get(key) for key in keys):
                        failures.append(f"attempt {attempt['id']}: invalid or mismatched raw scenario {scenario}")
                except (OSError, ValueError, KeyError, TypeError):
                    failures.append(f"attempt {attempt['id']}: malformed raw scenario {scenario}")
    if not completed_attempt(attempt, manifest):
        failures.append(f"attempt {attempt['id']}: {attempt.get('error', attempt.get('status'))}")
    failures.extend(attempt.get("fairness_failures", []))
    if set(attempt.get("rows", {})) != set(manifest["scenarios"]):
        failures.append(f"attempt {attempt['id']}: missing scenarios")
    return failures, plan_shapes, dict(invalid_scenarios)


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
            passed = {row["id"] for row in _load_json(Path(directory) / honua["id"] / "preflight-preflight.json")
                      if row["failure"] is None}
            config = _load_json(path / "preflight-input.json")
            requests = {r["id"]: r for r in config["requests"] + config["preflight_requests"]}
            values = _load_json(path / config["expected_file"]) if "expected_file" in config else None
            found = {}
            for row in _load_json(path / "preflight-preflight.json"):
                request = requests[row["id"]]
                answer = request["expected"] if values is None else values[request["expected_index"]]
                ignored = gsr_page_gap.ignored_parameters(request, row, answer, limit)
                if row["failure"] and row["id"] in passed and ignored:
                    found[row["id"]] = ignored
            if found:
                version = _load_json(path / "plugins.json")["versions"]["gs-gsr"]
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
            summary = {}
            if rows:
                for metric in ("throughput", "p50", "p95", "p99"):
                    values = [r[metric] if metric == "throughput" else r["latency_ms"][metric] for r in rows]
                    summary[metric] = {"median": statistics.median(values), "min": min(values), "max": max(values)}
                if all(r.get("http_req_duration_ms") for r in rows):
                    for metric in ("p50", "p95", "p99"):
                        values = [r["http_req_duration_ms"][metric] for r in rows]
                        summary[f"http_req_duration_{metric}"] = {
                            "median": statistics.median(values), "min": min(values), "max": max(values)
                        }
            by_scenario[scenario][server] = {"repetitions": rows, "summary_of_repetitions": summary}
            if budgeted(manifest):
                by_scenario[scenario][server]["explicit_errors"] = server_errors(
                    ({"server": server}, row) for row in rows).get(server)
        if scenario in failed_cells:
            continue
        measured = {server: data["repetitions"] for server, data in by_scenario[scenario].items()}
        if set(measured) == {"honua", "geoserver"} and all(measured.values()) and (
                metrics := leads_within_error_bound(measured)):
            within_error_bound[scenario] = metrics
        for rep in range(1, manifest["repetitions"] + 1):
            rows = {a["server"]: a["rows"][scenario] for a in attempts if completed_attempt(a, manifest)
                    and a["repetition"] == rep and scenario in a.get("rows", {})}
            if set(rows) == {"honua", "geoserver"}:
                h, g = rows["honua"], rows["geoserver"]
                pair = {"scenario": scenario, "repetition": rep,
                        "honua_over_geoserver_throughput": h["throughput"] / g["throughput"],
                        **{f"honua_over_geoserver_{p}": h["latency_ms"][p] / g["latency_ms"][p] if g["latency_ms"][p] else None
                           for p in ("p50", "p95", "p99")}}
                if h.get("http_req_duration_ms") and g.get("http_req_duration_ms"):
                    for p in ("p50", "p95", "p99"):
                        pair[f"honua_over_geoserver_http_req_duration_{p}"] = (
                            h["http_req_duration_ms"][p] / g["http_req_duration_ms"][p]
                            if g["http_req_duration_ms"][p] else None
                        )
                pairs.append(pair)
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
    complex_data = manifest.get("corpus_key") == "v2"
    dataset = manifest["corpus"]["dataset"] if complex_data else "100K points only"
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
        result.update({BUDGET_KEY: manifest[BUDGET_KEY], "invalid_rows": invalid_pairs,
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
    headline = dataset if complex_data else "100K points"
    lines = [f"GeoBench {manifest['mode']}: {headline}, {manifest['profile']}", "",
             f"Valid: {result['valid']}. Publishable: {result['publishable']}.", "",
             f"Server/database budget (each): {json.dumps(result['server_database_budget'], sort_keys=True)}.",
             f"Generator budget (same for both products): {json.dumps(result['generator_budget'], sort_keys=True)}.", ""]
    if "v2_ogc_work_mem_mib" in result:
        lines += [f"OGC v2 specifies PostgreSQL `work_mem` of {result['v2_ogc_work_mem_mib']} MiB on each database.", ""]
    if "cache_tier" in result:
        lines += [(f"Cache tier: `{result['cache_tier']}`. {result['cache_tier_reason']}. "
                  "These rows are diagnostic and never a win over the other server."), ""]
    lines.extend(f"- {reason}" for reason in dict.fromkeys(publication_failures))
    lines.extend(f"- unsupported in pair {gap['repetition']}: {gap['reason']} ({', '.join(gap['requests'])})"
                 for gap in unsupported)
    lines += report_lines(by_scenario, failed_cells, invalid_pairs)
    lines += [f"- no lead in `{scenario}` for {', '.join(metrics)}: it is within the error bound of the leading server"
              for scenario, metrics in within_error_bound.items()]
    if plan_shapes:
        lines += ["", "Preflight query plans (auto_explain, diagnostic):"] + [f"- {shape}" for shape in plan_shapes]
    lines += ["", "| Scenario | Server | Repetition | Offered req/s | Valid req/s | p50 ms | p95 ms | p99 ms | HTTP p50 ms | HTTP p95 ms | HTTP p99 ms | Late | Dropped |", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for scenario, servers in by_scenario.items():
        for server, data in servers.items():
            if data.get("status") == "failed":
                lines.append(f"| {scenario} | {server} | all | failed: {describe_counts(data['explicit_errors'])} explicit errors |"
                             + " — |" * 9)
                continue
            for row in data["repetitions"]:
                latency = row["latency_ms"]
                http_dur = row.get("http_req_duration_ms")
                http_cols = (
                    f"{http_dur['p50']:.2f} | {http_dur['p95']:.2f} | {http_dur['p99']:.2f}"
                    if http_dur else "n/a | n/a | n/a"
                )
                lines.append(f"| {scenario} | {server} | {row['repetition']} | {row.get('offered_rate') or 'closed loop'} | {row['throughput']:.2f} | {latency['p50']:.2f} | {latency['p95']:.2f} | {latency['p99']:.2f} | {http_cols} | {row['counts'].get('drain', 0)} | {row['counts'].get('dropped', 0)} |")
    lines += ["", "Per-repetition medians, ranges, paired ratios, failures and warmup/drain accounting are in report.json. No combined percentile or cross-protocol winner is computed."]
    (directory / "report.md").write_text("\n".join(lines) + "\n")
    return result
