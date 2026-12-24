#!/usr/bin/env python3
"""Collect observer controls and, for complex OGC comparisons, rotate the isolated generator."""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import random
import signal
import sys
import uuid
from functools import partial
from pathlib import Path

from feature_calibration import (
    GROUPS,
    ISOLATED,
    balanced_order,
    build_calibration_receipt,
    control_statistics,
    remote_host_identity,
    verify_distinct_generator,
)
from feature_evidence import (
    balanced_calibration,
    calibration_sample_failures,
    geoserver_logging_failures,
)
from feature_runtime import Observer
from feature_samples import artifact_matches, summarize


def load_runner():
    spec = importlib.util.spec_from_file_location("campaign", Path(__file__).with_name("run-feature-campaign.py"))
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def observer_order(seed, repetition):
    first = random.Random(seed).randrange(2)
    groups = ["observer_off", "observer_on"]
    return groups[(first + repetition - 1) % 2:] + groups[:(first + repetition - 1) % 2]


def combine_observations(summaries):
    return {
        "samples": sum(s["samples"] for s in summaries),
        "max_database_pressure": {key: max(s["max_database_pressure"][key] for s in summaries)
                                  for key in ("source_sessions", "source_active", "parallel_workers")},
        "failures": [failure for s in summaries for failure in s["failures"]],
        "observations": summaries,
    }


def recover_interrupted(runner, directory, manifest):
    """The caller owns the host lock; only this campaign's exact owned IDs qualify."""
    for ledger in directory.glob("observer-*-attempts.json"):
        attempts = json.loads(ledger.read_text())
        changed = False
        for attempt in attempts:
            if attempt.get("cleaned"):
                continue
            expected_owner = manifest["owner"] + "-" + attempt["id"]
            if not attempt["id"].startswith("observer-") or attempt.get("owner", expected_owner) != expected_owner:
                raise ValueError("Refusing cleanup of a calibration ledger with unrelated ownership")
            if attempt["status"] in {"scheduled", "running"}:
                attempt.update({"status": "interrupted", "error": "interrupted calibration retained; rerun creates new evidence"})
            # Discovery includes stopped containers. cleanup verifies labels again for every ID.
            identities = runner.record_resources(expected_owner)
            attempt.setdefault("resources", identities)
            attempt["cleanup_resources"] = identities
            runner.write(ledger, attempts)
            runner.cleanup(expected_owner, identities)
            attempt["cleaned"] = True
            changed = True
        if changed:
            runner.write(ledger, attempts)


def local_report(directory, manifest, attempts, scenarios):
    """Retain failures and raw evidence, and report deltas for complete controls."""
    balanced = balanced_calibration(manifest)
    failures = []
    expected = {(r, s) for r in range(1, 4) for s in manifest["servers"]}
    actual = [(a["repetition"], a["server"]) for a in attempts]
    if set(actual) != expected or len(actual) != len(set(actual)):
        failures.append("missing or duplicate scheduled calibration attempts")
    rows = []
    for server in manifest["servers"]:
        for scenario in scenarios:
            groups = {key: [] for key in (GROUPS if balanced else GROUPS[:2])}
            for attempt in attempts:
                if attempt["server"] != server:
                    continue
                if attempt["status"] != "passed":
                    failures.append(f"{attempt['id']}: {attempt['status']}: {attempt.get('error', '')}")
                for key, samples in groups.items():
                    sample = attempt.get("calibration_rows", {}).get(scenario, {}).get(key)
                    if sample:
                        samples.append(sample)
                        failures.extend(calibration_sample_failures(sample))
            if any(len(samples) != 3 for samples in groups.values()):
                failures.append(f"{server}/{scenario}: missing calibration samples")
                continue
            # Preserve diagnostic deltas even when clock evidence disqualifies calibration.
            # No delta based on invalid evidence can pass the overall validity gate below.
            if any(not isinstance(sample.get(metric), (int, float)) or not math.isfinite(sample[metric]) or sample[metric] <= 0
                   for samples in groups.values() for sample in samples for metric in ("throughput", "p95")):
                failures.append(f"{server}/{scenario}: invalid calibration statistics")
                continue
            stats = control_statistics(groups)
            summaries = stats["medians"]
            deltas = {metric: summaries["observer_on"][metric] / summaries["observer_off"][metric] - 1
                      for metric in ("throughput", "p95")}
            rows.append({"server": server, "scenario": scenario, "samples": groups,
                         "medians": summaries, "relative_change": deltas,
                         "within_five_percent": not stats["failures"]})
    # Recheck every retained artifact, including runtime, oracle, warmup and telemetry.
    for attempt in attempts:
        if attempt["status"] == "passed":
            failures.extend(geoserver_logging_failures(directory, attempt))
        if not attempt.get("artifact_sha256"):
            failures.append(f"{attempt['id']}: missing artifact integrity receipt")
        for relative, digest in attempt.get("artifact_sha256", {}).items():
            path = (directory / relative).resolve()
            if not path.is_relative_to(directory) or not path.is_file() or not artifact_matches(path, digest):
                failures.append(f"{attempt['id']}: missing or changed artifact {relative}")
    reason = "calibration alone is not a comparison" if balanced else "isolated generator calibration is still required"
    publication_failures = [reason, *sorted(set(failures))]
    publication_failures.extend(f"{row['server']}/{row['scenario']}: control variation exceeds 5%"
                                for row in rows if not row["within_five_percent"])
    if manifest["mode"] != "comparison":
        publication_failures.append("diagnostic phase durations are not comparison calibration")
    return {"binding": manifest["binding"], "valid": not failures,
            "within_five_percent": not failures and all(row["within_five_percent"] for row in rows),
            "publishable": False, "publication_failures": publication_failures,
            "local_generator_identity": manifest["host_identity"], "mode": manifest["mode"],
            "warmup_seconds": manifest["warmup"], "measurement_seconds": manifest["measurement"],
            "scenarios": rows, "failures": sorted(set(failures)), "attempts": attempts}


def collect_observer_samples(runner, manifest, scenarios, path, ids, db, config, attempt, save):
    observations = []
    attempt["calibration_rows"] = {}
    balanced = balanced_calibration(manifest)
    sampling = ({"validation_slots": manifest["corpus"]["mixed"], "window_requests": set(manifest["corpus"]["mixed"])}
                if balanced else {})
    attempt["observer_order"] = (balanced_order(attempt["repetition"]) if balanced
                                 else observer_order(manifest["seed"], attempt["repetition"]))
    save()
    for scenario in scenarios:
        parts = scenario.split(":")
        config.update({"scenario": parts[0], "vus": int(parts[2]) if len(parts) == 3 and parts[1] == "vus" else 10,
                       "rate": int(parts[2]) if len(parts) == 3 and parts[1] == "rate" else None})
        attempt["calibration_rows"][scenario] = {}
        for treatment in attempt["observer_order"]:
            print(f"{attempt['id']} {scenario} {treatment}: warmup, measurement, drain", flush=True)
            observer = Observer(path, list(ids.values()), db) if treatment == "observer_on" else None
            with observer if observer else contextlib.nullcontext():
                if observer:
                    observer.activity = scenario + ":calibration-warmup-and-drain"
                if treatment == ISOLATED:
                    name = scenario + "-isolated"
                    run = partial(runner.run_remote_k6, manifest["isolated_generator"], manifest["images"]["k6"]["reference"],
                                  manifest["generator_budget"], path.parent / "harness" / "src/tests", path,
                                  verify_transfer=True)
                else:
                    name = scenario + "-" + treatment
                    run = partial(runner.run_k6, ids, path)
                config.update({"phase": "warmup", "duration": manifest["warmup"]})
                warm_path, _ = run(config, name + "-warmup")
                warm = summarize(warm_path, manifest["warmup"], "warmup", **sampling)
                if warm["failures"]:
                    raise ValueError(f"Calibration warmup failed: {warm['failures']}")
                if observer:
                    observer.activity = scenario + ":calibration-measurement-and-drain"
                config.update({"phase": "measurement", "duration": manifest["measurement"]})
                raw, _ = run(config, name + "-measurement")
                result = summarize(raw, manifest["measurement"], **sampling)
                if result["failures"]:
                    raise ValueError(f"Calibration measurement failed: {result['failures']}")
                required = set(manifest["corpus"]["mixed"]) if parts[0] == "mixed" else {parts[0]}
                if not required <= set(result["requests"]):
                    raise ValueError("Calibration measurement omitted required corpus requests")
            if observer:
                observation = observer.summary()
                observations.append(observation)
                if observation["failures"] or not observation["samples"]:
                    raise ValueError("Calibration observer failed or did not drain")
            sample = {"throughput": result["throughput"], "p95": result["latency_ms"]["p95"],
                      "raw_points": str(raw), "sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
                      "measurement_seconds": manifest["measurement"], "repetition": attempt["repetition"],
                      "counts": result["counts"], "warmup": warm}
            attempt["calibration_rows"][scenario][treatment] = sample
            save()
    return combine_observations(observations)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True, help="Prepared campaign directory")
    parser.add_argument("--scenarios", help="Comma-separated subset; defaults to every prepared scenario")
    parser.add_argument("--cleanup-only", action="store_true", help="Clean interrupted owned fixtures without rerunning traffic; allowed after harness drift")
    args = parser.parse_args()
    runner = load_runner()
    directory = args.campaign.resolve()
    manifest = json.loads((directory / "campaign.json").read_text())
    if not directory.is_relative_to(runner.ROOT / "results"):
        parser.error("Campaign must be under results/")
    if args.cleanup_only:
        recover_interrupted(runner, directory, manifest)
        print("Interrupted calibration attempts retained; owned resources cleaned")
        return 0
    runner.verify_snapshot(directory, manifest)
    if runner.source_fingerprint() != manifest["harness"]["content"] or runner.host_identity() != manifest["host_identity"]:
        parser.error("Prepared harness or host identity changed; prepare a new campaign")
    if manifest.get("reuse_fixture") or manifest.get("smoke"):
        parser.error("Calibration requires fresh fixtures and normal phase durations")
    scenarios = args.scenarios.split(",") if args.scenarios else manifest["scenarios"]
    if not scenarios or len(scenarios) != len(set(scenarios)) or not set(scenarios) <= set(manifest["scenarios"]):
        parser.error("Calibration scenarios must be unique prepared scenarios")
    recover_interrupted(runner, directory, manifest)
    balanced = balanced_calibration(manifest)
    if balanced:
        if scenarios != manifest["scenarios"][:1]:
            parser.error("Rotating controls require only the scheduled mixed:vus:10 scenario")
        if any(directory.glob("observer-*")) or any(directory.glob("isolated-*")) or any(directory.glob("calibration-*")):
            parser.error("Rotating controls require a fresh campaign directory")
        remote_identity = remote_host_identity(runner, manifest["isolated_generator"])
        verify_distinct_generator(manifest["host_identity"], remote_identity)
    run_id = "observer-" + uuid.uuid4().hex[:10]
    attempts = []
    ledger = directory / (run_id + "-attempts.json")

    def save():
        runner.write(ledger, attempts)

    def workload(path, ids, db, config, attempt, save):
        return collect_observer_samples(runner, manifest, scenarios, path, ids, db, config, attempt, save)

    try:
        for repetition in range(1, 4):
            order = manifest["order"][(repetition - 1) % len(manifest["order"])]
            for server in order:
                attempt = {"id": f"{run_id}-pair{repetition}-{server}", "server": server,
                           "repetition": repetition, "status": "scheduled"}
                attempts.append(attempt)
                save()
                runner.execute_attempt(directory, manifest, attempt, save, calibration_workload=workload)
    finally:
        result = local_report(directory, manifest, attempts, scenarios)
        if balanced:
            result["isolated_generator_identity"] = remote_identity
        output = directory / (run_id + "-report.json")
        runner.write(output, result)
        if not result["valid"]:
            outcome = "incomplete or invalid"
        elif not result["within_five_percent"]:
            outcome = "rejected (variation exceeds 5%)"
        else:
            outcome = "awaiting raw replay" if balanced else "awaiting isolated controls"
        print(f"Control evidence saved to {output}. Calibration {outcome}.", flush=True)
    if balanced and result["valid"]:
        if remote_host_identity(runner, manifest["isolated_generator"]) != remote_identity:
            raise ValueError("Generator drift during calibration")
        for row in result["scenarios"]:
            server = row["server"]
            receipt, reasons = build_calibration_receipt(
                manifest, result, row["samples"][ISOLATED], remote_identity, row["scenario"], server, directory)
            runner.write(directory / f"calibration-{server}.json", receipt)
            if reasons:
                print(f"{server} rejected: {reasons}", flush=True)
    # paired_features replays both complete ledgers and applies the 5% gates before timing.
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    def interrupt(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupt)
    with open(f"/tmp/geobench-feature-campaign-{os.getuid()}.lock", "a") as host_lock:
        try:
            fcntl.flock(host_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another feature campaign owns this host's measurement lock")
        sys.exit(main())
