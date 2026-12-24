"""Replay OGC generator controls, including both original failed campaigns.

Only the repeat's own controls can qualify its measurements. Medians pooled
over the two campaigns are a sensitivity check, never an acceptance gate.
"""
from datetime import datetime
from pathlib import Path

import feature_evidence as evidence
import feature_samples
import paired_features as paired
from feature_calibration import (
    GROUPS,
    ISOLATED,
    METRICS,
    OFF,
    ON,
    balanced_order,
    verify_distinct_generator,
)
from feature_calibration import control_statistics as _statistics
from feature_contract import DRAIN_SECONDS
from paired_features import SERVERS, read, require

SCENARIO = "mixed:vus:10"


def _preflight(directory, plan, attempt):
    import full_suite as suite
    import full_suite_preflight

    prefix = attempt["id"]
    folder = directory / prefix
    hashes = attempt["artifact_sha256"]
    for name, digest in hashes.items():
        path = (directory / name).resolve()
        require(path.parent == folder and path.relative_to(directory).as_posix() == name
                and feature_samples.artifact_matches(path, digest), f"Missing or altered control artifact: {name}")
    v1 = plan["corpus_key"] == "v1"
    required = ("database.json", "oracle.json", "preflight-input.json", "preflight-preflight.json",
                "preflight.log" if v1 else "oracle-values.json")
    require(attempt["cleaned"] is True and attempt["rows"] == {}
            and all(f"{prefix}/{name}" in hashes for name in required), "Incomplete control setup")
    database = evidence.verify_ogc_database(directory, plan, attempt)
    if v1:
        suite.check_fields(database, {"rows": 100000, "analyzed": True})
    else:
        suite.check_v2_ogc_statistics(directory, attempt)
        counts = suite.PLAN["feature"]["v2_table_rows"]
        suite.check_fields(database, {"table_rows": counts, "rows": sum(counts.values()), "analyzed": True})
    base = read(folder / "preflight-input.json")
    oracle = read(folder / "oracle.json")
    fixed = plan["corpus"]["requests"]
    require(base["drain"] == DRAIN_SECONDS and base["protocol"] == "ogc" and base["compression"] == "identity"
            and "mixed_validation_offset" not in base
            and base["require_exact_count"] is True and base["mixed"] == plan["corpus"]["mixed"]
            and len(oracle["requests"]) == len(fixed) and len(base["requests"]) == len(fixed)
            and [r["id"] for r in base["preflight_requests"]] == ["ordering-desc"],
            "Control input differs from the scheduled workload")
    for request, expected in zip(oracle["requests"], fixed, strict=True):
        suite.check_fields(request, expected)
    inputs = base["requests"] + base["preflight_requests"]
    specs = fixed + [{"id": "ordering-desc", "order": "desc"}]
    if v1:
        full_suite_preflight.check_ogc_preflight_input(plan, attempt, base)
        full_suite_preflight.check_inline_oracle(plan, attempt, base, oracle)
        full_suite_preflight.logged_preflight(folder, attempt["server"], "preflight")
        values = None
    else:
        values = read(folder / "oracle-values.json")
    if not v1 and evidence.balanced_calibration(plan):
        suite.check_fields(base, {"expected_file": "oracle-values.json", "phase": "warmup", "duration": 1,
                                  "scenario": fixed[0]["id"], "vus": 1, "validation_sample_rate": 1})
    queries = oracle["requests"] + oracle["preflight_requests"]
    checks = []
    if not v1:
        require(len(values) == len(queries), "Wrong calibration oracle size")
    for idx, (request, query, spec) in enumerate(zip(inputs, queries, specs, strict=True)):
        count = len(query["expected"]["features"])
        if v1 or evidence.balanced_calibration(plan):
            full_suite_preflight.preflight_query(plan["corpus"], attempt["server"], "ogc", request, spec, values, idx)
        if v1:
            require(count <= spec.get("limit", plan["corpus"]["limit"]), "Oversized control page")
        else:
            expected = {k: v for k, v in query.items() if k != "expected"}
            expected.update(expected_index=idx, expected_count=count)
            require(query["expected"] == values[idx] and request == expected, "Calibration input does not match the oracle")
        checks.append({"id": query["id"], "returned": count, "expected": count, "countMetadata": "number", "encoding": "identity"})
    require(len(checks) == len(fixed) + 1 and checks == attempt["response_contract"],
            "Failed or incomplete calibration preflight")
    checks = [dict(row, failure=None) for row in checks]
    require(read(folder / "preflight-preflight.json") == checks, "Altered calibration preflight")
    return base, checks


def _sample(directory, plan, attempt, setup, group, row, used):
    import full_suite_preflight

    prefix = attempt["id"]
    treatment = "isolated" if group == ISOLATED else group
    hashes = attempt["artifact_sha256"]
    base, checks = setup
    selected = set(plan["corpus"]["mixed"])
    for phase in ("warmup", "measurement"):
        name = f"{prefix}/{SCENARIO}-{treatment}-{phase}"
        points = name + ".jsonl"
        expected = dict(base, scenario="mixed", phase=phase, duration=plan[phase],
                        vus=10, validation_sample_rate=100, rate=None)
        require(all(name + suffix in hashes for suffix in ("-input.json", "-preflight.json", ".jsonl"))
                and read(directory / (name + "-input.json")) == expected
                and read(directory / (name + "-preflight.json")) == checks, "Control input or preflight changed")
        if plan["corpus_key"] == "v1":
            require(name + ".log" in hashes, "Missing control preflight log")
            full_suite_preflight.logged_preflight(directory / prefix, attempt["server"], Path(name).name)
        digest = hashes[points]
        if group == ISOLATED and evidence.balanced_calibration(plan):
            status = name + "-status.json"
            require(status in hashes and read(directory / status) == {"k6_status": 0, "points_sha256": digest},
                    "Isolated control transfer or exit status mismatch")
        require(digest not in used, "Reused calibration stream")
        used.add(digest)
        slots = plan["corpus"]["mixed"] if evidence.balanced_calibration(plan) else None
        raw = feature_samples.summarize(directory / points, plan[phase], phase, window_requests=selected, validation_slots=slots)
        require(not raw["failures"] and not raw["counts"].get("clock_anomalies")
                and not raw["counts"].get("dropped") and set(raw["requests"]) == selected,
                "Incomplete or invalid control window")
        if phase == "warmup":
            require(row["warmup"] == raw, "Calibration warmup mismatch")
        else:
            require(row["counts"] == raw["counts"] and row["throughput"] == raw["throughput"]
                    and row["p95"] == raw["latency_ms"]["p95"] and row["repetition"] == attempt["repetition"]
                    and row["measurement_seconds"] == plan[phase] and row["sha256"] == digest
                    and Path(row["raw_points"]).parts[-3:] == (directory.name, *Path(points).parts),
                    "Calibration sample differs from its raw stream")


def _ledger(directory, plan, path, report, server, used):
    import full_suite_preflight

    name = path.name.removesuffix("-report.json")
    require(report["binding"] == plan["binding"] and report["attempts"] == read(directory / (name + "-attempts.json")),
            "Control report and ledger disagree")
    paired.verify_attempts(directory, report, [[server]] * 3 if server else paired.ORDER[:3], "ogc")
    balanced = evidence.balanced_calibration(plan)
    require(not (balanced and server), "Unexpected independent generator control")
    treatments = GROUPS if balanced else ((ISOLATED,) if server else (OFF, ON))
    groups = {s: {g: [] for g in treatments} for s in ([server] if server else SERVERS)}
    oracles = set()
    for attempt in report["attempts"]:
        rep = attempt["repetition"]
        arm = attempt["server"]
        suffix = "rep" if server else "pair"
        require(attempt["id"] == f"{name}-{suffix}{rep}-{arm}", "Unbound control attempt")
        setup = _preflight(directory, plan, attempt)
        if plan["corpus_key"] == "v1":
            oracles.add(full_suite_preflight.query_oracle_fingerprint(setup[0]))
            require(len(oracles) == 1, "Control database oracles disagree across fixtures")
        if server:
            require(set(attempt["isolated_rows"]) == {SCENARIO}, "Unexpected isolated scenarios")
            rows = {ISOLATED: attempt["isolated_rows"][SCENARIO]}
        else:
            order = balanced_order(rep) if balanced else ([ON, OFF] if rep == 2 else [OFF, ON])
            require(set(attempt["calibration_rows"]) == {SCENARIO}
                    and attempt["observer_order"] == order,
                    "Observer scenario or treatment order changed")
            rows = attempt["calibration_rows"][SCENARIO]
            require(not balanced or list(rows) == order, "Wrong recorded treatment order")
        require(set(rows) == set(groups[arm]), "Wrong control treatments")
        for key, row in rows.items():
            _sample(directory, plan, attempt, setup, key, row, used)
            groups[arm][key].append(row)
    return groups


def _observer(directory, plan, used):
    [path] = directory.glob("observer-*-report.json")
    report = read(path)
    groups = _ledger(directory, plan, path, report, None, used)
    require(report["local_generator_identity"] == plan["host_identity"] and report["failures"] == []
            and report["mode"] == plan["mode"] and report["warmup_seconds"] == plan["warmup"]
            and report["measurement_seconds"] == plan["measurement"], "Invalid observer setup")
    passed = True
    for server, row in zip(SERVERS, report["scenarios"], strict=True):
        stats = _statistics(groups[server])
        medians = stats["medians"]
        changes = {k: medians[ON][k] / medians[OFF][k] - 1 for k in METRICS}
        require(row["scenario"] == SCENARIO and row["server"] == server and row["samples"] == groups[server]
                and row["medians"] == medians and row["relative_change"] == changes
                and row["within_five_percent"] is (not stats["failures"]), "Observer report differs from raw data")
        passed &= not stats["failures"]
    require(report["within_five_percent"] is passed, "Observer gate mismatch")
    return groups, passed


def _isolated(directory, plan, probe, path, server, samples, used):
    report = read(path)
    groups = _ledger(directory, plan, path, report, server, used)
    samples.update(groups[server])
    remote = report["isolated_generator_identity"]
    require(report["server"] == server and report["scenarios"] == {SCENARIO: samples[ISOLATED]}
            and remote["boot_id"] == probe["boot_id"] and remote["logical_cpus"] == probe["docker_cpus"],
            "Isolated report or host mismatch")
    return _receipt(directory, plan, server, samples, remote)


def _receipt(directory, plan, server, samples, remote):
    receipt = read(directory / f"calibration-{server}.json")
    expected = {"server": server, "scenario": SCENARIO, "binding": plan["binding"],
                "local_generator_identity": plan["host_identity"], "isolated_generator_identity": remote}
    for group, rows in samples.items():
        expected[group] = [dict({k: row[k] for k in ("throughput", "p95", "measurement_seconds", "sha256")},
                                raw_points=str(Path(*Path(row["raw_points"]).parts[-2:]))) for row in rows]
    require(receipt == expected, "Calibration receipt mismatch")
    for group in GROUPS:
        for row in receipt[group]:
            row["raw_points"] = str(directory / row["raw_points"])
    reasons = evidence.calibration_failures(receipt, plan["binding"])
    require(reasons == _statistics(samples)["failures"], "Non-threshold calibration failure")
    return reasons


def review_balanced(directory, plan, probe, used=None):
    """Verify all 36 raw windows before admitting any comparison traffic."""
    require(evidence.balanced_calibration(plan), "Missing within-fixture calibration design")
    require(probe["docker_cpus"] == plan["generator_budget"]["cpus"] and probe["boot_id"]
            and probe["k6_image_id"] == plan["images"]["k6"]["id"], "Wrong control generator")
    [path] = directory.glob("observer-*-report.json")
    require(not any(directory.glob("isolated-*"))
            and list(directory.glob("observer-*-attempts.json")) == [path.with_name(path.name.replace("-report", "-attempts"))]
            and set(directory.glob("calibration-*.json")) == {directory / f"calibration-{s}.json" for s in SERVERS},
            "Unscheduled generator control")
    groups, passed = _observer(directory, plan, set() if used is None else used)
    remote = read(path)["isolated_generator_identity"]
    verify_distinct_generator(plan["host_identity"], remote)
    require(remote.get("node") and remote["boot_id"] == probe["boot_id"] and remote["logical_cpus"] == probe["docker_cpus"],
            "Isolated generator host mismatch")
    failures = {}
    for server in SERVERS:
        reasons = _receipt(directory, plan, server, groups[server], remote)
        if reasons:
            failures[server] = reasons
    require(passed == (not failures), "Combined calibration gate mismatch")
    return groups, remote, failures


def _terminal(directory, status, step, failures):
    if step == "observer":
        reason = "ValueError: Observer calibration failed, see observer report"
    elif step == "verify-calibration":
        reason = f"ValueError: Balanced calibration failed: {failures}"
    else:
        server = step.removeprefix("isolated-")
        reason = "ValueError: run-isolated-generator.py exited 1, see runner.log and retained reports"
        require(f"calibration-{server}.json, but failed gates: {failures}" in (directory / "runner.log").read_text(),
                "Missing terminal calibration rejection")
    require(status["status"] == "failed" and status["step"] == step and status["reason"] == reason
            and read(directory / "attempts.json") == [] and not any(directory.glob("pair*"))
            and not any((directory / f"{name}.json").exists()
                        for name in ("both-calibrations", "report", "generator-probe-after")),
            "Unexpected failure mode or measurements after failed control")


def _independent(directory, plan, probe, used):
    require(probe["docker_cpus"] == plan["generator_budget"]["cpus"] and probe["boot_id"]
            and probe["k6_image_id"] == plan["images"]["k6"]["id"], "Wrong control generator")
    groups, passed = _observer(directory, plan, used)
    reports = list(directory.glob("isolated-*-report.json"))
    expected = set()
    failed_step, failures = "observer", []
    for server in SERVERS:
        if not passed:
            break
        [path] = [p for p in reports if read(p)["server"] == server]
        expected.add(path)
        failures = _isolated(directory, plan, probe, path, server, groups[server], used)
        passed = not failures
        failed_step = "isolated-" + server
    require(set(reports) == expected
            and set(directory.glob("isolated-*-attempts.json")) ==
            {p.with_name(p.name.replace("-report.json", "-attempts.json")) for p in expected}
            and set(directory.glob("calibration-*.json")) ==
            {directory / f"calibration-{s}.json" for s in SERVERS if ISOLATED in groups[s]},
            "Unscheduled isolated controls")
    return groups, passed, failed_step, failures


def _attempt(directory, used, corpus="v2"):
    import full_suite as suite
    import full_suite_plan

    job = full_suite_plan.feature_job("ogc", corpus)
    plan = suite.feature_plan(directory, {job["id"]: job})
    require(corpus in {"v1", "v2"} and evidence.record_invalid_windows(plan) == (corpus == "v2")
            and plan["scenarios"][0] == SCENARIO, "Wrong control workload")
    status = read(directory / "runner-status.json")
    probe = read(directory / "generator-probe.json")
    if evidence.balanced_calibration(plan):
        groups, _, failures = review_balanced(directory, plan, probe, used)
        passed, failed_step = not failures, "verify-calibration"
    else:
        groups, passed, failed_step, failures = _independent(directory, plan, probe, used)
    if passed:
        paired.verify_calibrations(directory, plan)
        require((status["step"], status["status"]) in {("complete", "passed"), ("comparison", "failed"),
                                                      ("verify-comparison", "failed")}, "Incomplete repeat")
    else:
        _terminal(directory, status, failed_step, failures)
    result = {"campaign": directory.name, "passed": passed, "step": status["step"],
              "servers": {s: _statistics(groups[s]) for s in SERVERS}}
    if "v2_ogc_work_mem_mib" in plan:
        result["v2_ogc_work_mem_mib"] = plan["v2_ogc_work_mem_mib"]
    # A fresh checkout has a new empty Git commit; every file digest must still match.
    settings = {k: v for k, v in plan.items() if k not in {"binding", "calibration", "owner", "host", "fixtures"}}
    settings["harness"] = plan["harness"]["content"]
    return result, settings, probe, status


def review_attempt(directory):
    """Replay one terminal control ledger, whether accepted or rejected."""
    directory = Path(directory).resolve()
    return _attempt(directory, set(), read(directory / "campaign.json")["corpus_key"])[0]


def review(r7_dir, r8_dir):
    used = set()
    first, settings, probe, status = _attempt(Path(r7_dir).resolve(), used)
    second, other, repeat_probe, repeat_status = _attempt(Path(r8_dir).resolve(), used)
    require(first["campaign"] != second["campaign"] and not first["passed"] and first["step"] == "isolated-honua"
            and settings == other and probe == repeat_probe
            and status["runner_sha256"] == repeat_status["runner_sha256"]
            and datetime.fromisoformat(status["utc"]) < datetime.fromisoformat(repeat_status["utc"]),
            "Expected one later repeat of the rejected Honua control on the unchanged host and harness")
    pooled = {}
    for server in SERVERS:
        a, b = (attempt["servers"][server]["samples"] for attempt in (first, second))
        pooled[server] = _statistics({g: a[g] + b[g] for g in GROUPS if g in a and g in b})
    return {"scenario": SCENARIO, "threshold_pct": 5, "original": first, "repeat": second, "pooled_sensitivity": pooled}
