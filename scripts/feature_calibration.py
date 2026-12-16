"""Generator controls shared by feature collection and offline replay."""
import json
import os
import subprocess
from pathlib import Path
from statistics import median

from feature_evidence import calibration_failures

GROUPS = ("observer_off", "observer_on", "isolated_generator")
METRICS = ("throughput", "p95")
OFF, ON, ISOLATED = GROUPS
LIMIT = .05 + 1e-9


def balanced_order(repetition):
    """Give each generator treatment one turn in every position per server."""
    if repetition not in (1, 2, 3):
        raise ValueError("Expected three calibration repetitions")
    start = repetition - 1
    return list(GROUPS[start:] + GROUPS[:start])


def control_statistics(groups):
    """Use the same ratios, precision and failure order as calibration_failures."""
    samples = {key: [{m: row[m] for m in METRICS} for row in rows] for key, rows in groups.items()}
    medians = {g: {m: median(row[m] for row in rows) for m in METRICS} for g, rows in samples.items()}
    changes = {"observer_on_vs_off": {m: medians[ON][m] / medians[OFF][m] - 1 for m in METRICS}}
    failures = []
    for metric in METRICS:
        if ISOLATED in groups:
            for group in (OFF, ON):
                delta = medians[group][metric] / medians[ISOLATED][metric] - 1
                changes.setdefault(group + "_vs_isolated", {})[metric] = delta
                if abs(delta) > LIMIT:
                    failures.append(f"local setup unsuitable: {group} {metric} varies by more than 5%")
        if abs(changes["observer_on_vs_off"][metric]) > LIMIT:
            failures.append(f"observer overhead exceeds 5%: {metric}")
    return {"samples": samples, "medians": medians, "failures": failures,
            "deltas_pct": {key: {m: 100 * value for m, value in row.items()} for key, row in changes.items()}}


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
