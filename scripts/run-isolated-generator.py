#!/usr/bin/env python3
"""Collect isolated same-VPC load-generator calibration samples and build calibration receipts."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

from feature_contract import DEFAULT_VALIDATION_SAMPLE_RATE, generator_budget
from feature_evidence import HOST_MEASUREMENT_LOCK, calibration_failures, summarize


def load_runner():
    spec = importlib.util.spec_from_file_location("campaign", Path(__file__).with_name("run-feature-campaign.py"))
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def remote_host_identity(runner, remote):
    """Inspect the remote generator VM identity over SSH without transferring secrets."""
    ssh = runner.ssh_base_args(remote)
    probe = (
        "python3 -c 'import json, os, platform; from pathlib import Path; "
        "boot = Path(\"/proc/sys/kernel/random/boot_id\").read_text().strip(); "
        "mem = Path(\"/proc/meminfo\").read_text().splitlines()[0]; "
        "print(json.dumps({\"node\": platform.node(), \"platform\": platform.platform(), "
        "\"logical_cpus\": os.cpu_count(), \"boot_id\": boot, \"memory_total\": mem}))'"
    )
    output = subprocess.check_output([*ssh, remote["generator_host"], probe], text=True, timeout=30).strip()
    identity = json.loads(output)
    if not identity.get("node") or not identity.get("boot_id"):
        raise ValueError("Missing remote generator host identity fields")
    return identity


def verify_distinct_generator(local_identity, remote_identity):
    """Fail closed if the remote generator VM appears to be the same host as the SUT."""
    if not isinstance(local_identity, dict) or not isinstance(remote_identity, dict):
        raise TypeError("Local and isolated generator identities must be JSON objects")
    if not local_identity or not remote_identity:
        raise ValueError("Missing local or isolated generator identity")
    if local_identity == remote_identity:
        raise ValueError("Isolated generator identity matches local host; use a separate VM")
    local_node = local_identity.get("node")
    remote_node = remote_identity.get("node")
    if local_node and remote_node and local_node == remote_node:
        raise ValueError(f"Isolated generator node '{remote_node}' matches local SUT node; use a separate VM")


def build_calibration_receipt(manifest, observer_report, isolated_samples, remote_identity, scenario, server, base_dir):
    """Assemble a comparison-mode calibration.json receipt and validate it fail-closed."""
    if observer_report.get("binding") != manifest["binding"]:
        raise ValueError("Observer calibration report binding does not match prepared campaign")
    if not observer_report.get("valid"):
        raise ValueError("Observer calibration report is not valid")
    matched = [row for row in observer_report.get("scenarios", [])
               if row.get("server") == server and row.get("scenario") == scenario]
    if len(matched) != 1:
        raise ValueError(f"Observer calibration report missing {server}/{scenario}")
    obs_samples = matched[0]["samples"]

    def normalize(sample):
        raw_path = Path(sample["raw_points"]).resolve()
        relative = os.path.relpath(raw_path, Path(base_dir).resolve())
        return {
            "throughput": sample["throughput"],
            "p95": sample["p95"],
            "raw_points": relative,
            "sha256": sample["sha256"],
            "measurement_seconds": sample["measurement_seconds"],
        }

    receipt = {
        "binding": manifest["binding"],
        "server": server,
        "scenario": scenario,
        "local_generator_identity": manifest["host_identity"],
        "isolated_generator_identity": remote_identity,
        "observer_off": [normalize(s) for s in obs_samples["observer_off"]],
        "observer_on": [normalize(s) for s in obs_samples["observer_on"]],
        "isolated_generator": [normalize(s) for s in isolated_samples],
    }
    # Validate paths resolved against base_dir before writing.
    resolved = {
        **receipt,
        **{key: [{**row, "raw_points": str((Path(base_dir) / row["raw_points"]).resolve())}
                 for row in receipt[key]]
           for key in ("observer_off", "observer_on", "isolated_generator")},
    }
    reasons = calibration_failures(resolved, manifest["binding"])
    return receipt, reasons


def collect_isolated_samples(runner, manifest, remote, scenarios, path, ids, db, config, attempt, save):
    """Run 3 warmup/measurement/drain repetitions from the remote same-VPC k6 host."""
    attempt["isolated_rows"] = {}
    save()
    load_budget = manifest.get("generator_budget", generator_budget())
    tests_dir = Path(path).parent / "harness" / "src/tests"
    k6_image = manifest["images"]["k6"]["reference"]
    timed_sample_rate = manifest.get("validation_sample_rate", DEFAULT_VALIDATION_SAMPLE_RATE)
    for scenario in scenarios:
        parts = scenario.split(":")
        config.update({
            "scenario": parts[0],
            "vus": int(parts[2]) if len(parts) == 3 and parts[1] == "vus" else 10,
            "rate": int(parts[2]) if len(parts) == 3 and parts[1] == "rate" else None,
            "validation_sample_rate": timed_sample_rate,
        })
        print(f"{attempt['id']} {scenario} isolated_generator: warmup, measurement, drain", flush=True)
        config.update({"phase": "warmup", "duration": manifest["warmup"]})
        warm_path, _ = runner.run_remote_k6(remote, k6_image, load_budget, tests_dir, path, config, scenario + "-isolated-warmup")
        warm = summarize(warm_path, manifest["warmup"], "warmup")
        if warm["failures"]:
            raise ValueError(f"Isolated warmup failed: {warm['failures']}")
        config.update({"phase": "measurement", "duration": manifest["measurement"]})
        raw, _ = runner.run_remote_k6(remote, k6_image, load_budget, tests_dir, path, config, scenario + "-isolated-measurement")
        result = summarize(raw, manifest["measurement"])
        if result["failures"]:
            raise ValueError(f"Isolated measurement failed: {result['failures']}")
        required = set(manifest["corpus"]["mixed"]) if parts[0] == "mixed" else {parts[0]}
        if not required <= set(result["requests"]):
            raise ValueError("Isolated measurement omitted required corpus requests")
        sample = {
            "throughput": result["throughput"],
            "p95": result["latency_ms"]["p95"],
            "raw_points": str(raw),
            "sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
            "measurement_seconds": manifest["measurement"],
            "repetition": attempt["repetition"],
            "counts": result["counts"],
            "warmup": warm,
        }
        attempt["isolated_rows"][scenario] = sample
        save()
    return {
        "samples": 1,
        "max_database_pressure": {"source_sessions": 0, "source_active": 0, "parallel_workers": 0},
        "failures": [],
        "interpretation": "Isolated remote generator calibration run (no local 5-second observer during measured window).",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True, help="Prepared campaign directory under results/")
    parser.add_argument("--generator-host", required=True, help="SSH target (user@host) of the dedicated same-VPC generator VM")
    parser.add_argument("--sut-host", required=True, help="Private VPC IP or hostname the generator VM uses to reach this SUT")
    parser.add_argument("--sut-bind-ip", default="0.0.0.0", help="Interface IP to bind the ephemeral SUT port (default 0.0.0.0)")
    parser.add_argument("--ssh-key", help="Optional SSH private key path")
    parser.add_argument("--ssh-port", type=int, help="Optional SSH port")
    parser.add_argument("--server", choices=("honua", "geoserver"), default="honua",
                        help="Server used for isolated calibration (default: honua)")
    parser.add_argument("--scenarios", help="Comma-separated subset of prepared scenarios (default: first prepared scenario)")
    parser.add_argument("--observer-report", type=Path,
                        help="Optional observer-*-report.json to combine into a complete calibration.json receipt")
    parser.add_argument("--output-calibration", type=Path,
                        help="Output path for combined calibration.json (defaults to <campaign>/calibration-receipt.json)")
    args = parser.parse_args(argv)
    runner = load_runner()
    directory = args.campaign.resolve()
    if not directory.is_relative_to(runner.ROOT / "results"):
        parser.error("Campaign must be under results/")
    manifest = json.loads((directory / "campaign.json").read_text())
    runner.verify_snapshot(directory, manifest)
    if runner.source_fingerprint() != manifest["harness"]["content"] or runner.host_identity() != manifest["host_identity"]:
        parser.error("Prepared harness or host identity changed; prepare a new campaign")
    if manifest.get("reuse_fixture") or manifest.get("smoke"):
        parser.error("Isolated calibration requires fresh fixtures and normal phase durations")
    if args.server not in manifest["servers"]:
        parser.error(f"Server {args.server} is not in prepared campaign servers")
    scenarios = args.scenarios.split(",") if args.scenarios else manifest["scenarios"][:1]
    if not scenarios or len(scenarios) != len(set(scenarios)) or not set(scenarios) <= set(manifest["scenarios"]):
        parser.error("Calibration scenarios must be unique prepared scenarios")

    remote = {"generator_host": args.generator_host, "sut_host": args.sut_host, "sut_bind_ip": args.sut_bind_ip}
    if args.ssh_key:
        remote["ssh_key"] = args.ssh_key
    if args.ssh_port:
        remote["ssh_port"] = args.ssh_port
    remote_identity = remote_host_identity(runner, remote)
    verify_distinct_generator(manifest["host_identity"], remote_identity)

    run_id = "isolated-" + uuid.uuid4().hex[:10]
    attempts = []
    ledger = directory / (run_id + "-attempts.json")
    effective_manifest = {**manifest, "isolated_generator": remote}

    def save():
        runner.write(ledger, attempts)

    def workload(path, ids, db, config, attempt, save_fn):
        return collect_isolated_samples(runner, effective_manifest, remote, scenarios, path, ids, db, config, attempt, save_fn)

    for repetition in range(1, 4):
        attempt = {"id": f"{run_id}-rep{repetition}-{args.server}", "server": args.server,
                   "repetition": repetition, "status": "scheduled"}
        attempts.append(attempt)
        save()
        runner.execute_attempt(directory, effective_manifest, attempt, save, calibration_workload=workload)

    samples_by_scenario = {
        scenario: [a["isolated_rows"][scenario] for a in attempts
                   if a.get("status") == "passed" and scenario in a.get("isolated_rows", {})]
        for scenario in scenarios
    }
    report_data = {
        "binding": manifest["binding"],
        "server": args.server,
        "isolated_generator_identity": remote_identity,
        "scenarios": samples_by_scenario,
        "valid": all(a.get("status") == "passed" for a in attempts) and all(len(v) == 3 for v in samples_by_scenario.values()),
        "attempts": attempts,
    }
    report_path = directory / (run_id + "-report.json")
    runner.write(report_path, report_data)
    print(f"Isolated generator evidence: {report_path}; valid={report_data['valid']}", flush=True)

    if args.observer_report and report_data["valid"]:
        observer_report = json.loads(args.observer_report.read_text())
        out_path = (args.output_calibration or (directory / "calibration-receipt.json")).resolve()
        receipt, reasons = build_calibration_receipt(
            manifest, observer_report, samples_by_scenario[scenarios[0]],
            remote_identity, scenarios[0], args.server, out_path.parent,
        )
        runner.write(out_path, receipt)
        if reasons:
            print(f"Calibration receipt written to {out_path}, but failed gates: {reasons}", flush=True)
            return 1
        print(f"Calibration receipt PASSED all gates: {out_path}", flush=True)
    return 0 if report_data["valid"] else 1


if __name__ == "__main__":
    def interrupt(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupt)
    with open(HOST_MEASUREMENT_LOCK, "a") as host_lock:
        try:
            fcntl.flock(host_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another feature campaign owns this host's measurement lock")
        sys.exit(main())
