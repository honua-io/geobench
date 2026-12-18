#!/usr/bin/env python3
"""Run once from the deployed campaign-tools Git root on the SUT. One calibrated job per independent SUT/generator pair."""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from feature_calibration import GROUPS
from feature_contract import MODES, validate_plugin_jars
from feature_evidence import (
    artifact_matches,
    balanced_calibration,
    calibration_failures,
)
from feature_runtime import validate_ogc_work_mem

SERVERS = ["honua", "geoserver"]

ORDER = [SERVERS, SERVERS[::-1], SERVERS, SERVERS[::-1], SERVERS]
FEATURE = "run-feature-campaign.py"
GEOSERVER_RELEASES = {
    "ogc": {"3.0.2", "3.0.3"},
    "wms": {"3.0.2", "3.0.3"},
    "gsr": {"3.0.3-SNAPSHOT", "3.0.3"},
}


def require(test, message):
    if not test:
        raise ValueError(message)


def read(file):
    return json.loads(file.read_text())


def write(file, data):
    temp = file.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n")
    temp.replace(file)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def private_ip(value):
    ip = ipaddress.IPv4Address(value)
    require(any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8",
                "172.16.0.0/12", "192.168.0.0/16")), "Expected RFC1918 private IPv4")
    return str(ip)


def remote_config():
    sut = private_ip(os.environ["PRIVATE_SUT_IP"])
    user, _, host = os.environ["GENERATOR_SSH"].partition("@")
    require(user == "ubuntu" and private_ip(host) != sut, "Expected ubuntu@<distinct private IPv4>")
    port = int(os.getenv("GENERATOR_SSH_PORT", "22"))
    require(0 < port < 65536, "Invalid SSH port")
    key = Path(os.environ["GENERATOR_SSH_KEY"])
    require(key.is_absolute() and key.is_file() and not key.resolve().is_relative_to(Path.cwd())
            and not key.stat().st_mode & 0o077, "Use an absolute private key outside the checkout, mode 0600")
    return {"generator_host": f"ubuntu@{host}", "sut_host": sut, "sut_bind_ip": sut,
                "ssh_key": str(key), "ssh_port": port}


def probe(remote, image):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
           "-i", remote["ssh_key"], "-p", str(remote["ssh_port"]), remote["generator_host"],
           "cat /proc/sys/kernel/random/boot_id && docker info --format '{{.NCPU}}' && "
           "docker image inspect --format '{{.Id}}' " + shlex.quote(image["reference"])]
    boot, cpus, k6 = subprocess.check_output(cmd, timeout=30, text=True).strip().splitlines()
    require(boot and boot != Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "Generator must use a separate kernel")
    require(int(cpus) >= 8 and k6 == image["id"], "Remote k6 image or CPU budget mismatch")
    return {"boot_id": boot, "docker_cpus": int(cpus), "k6_image_id": k6}


def run(directory, name, *args):
    cmd = [sys.executable, "-B", "-u", "scripts/" + name, *map(str, args)]
    with (directory / "runner.log").open("a") as log, subprocess.Popen(
        cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        umask=0o022 if "--prepare-only" in args else 0o077,
    ) as proc:
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait()
            raise
    require(code == 0, f"{name} exited {code}, see runner.log and retained reports")


def verify_plan(plan, remote, job, revision):
    from feature_managed_kms import kms_binding
    expected = dict(mode="comparison", protocol=job["protocol"], corpus_key=job["corpus"], **MODES["comparison"],
                    order=ORDER, scenarios=list(job["scenarios"]),
                    servers=SERVERS, seed=42, honua_profile="automatic-bounded",
                    validation_sample_rate=100, compression="identity", number_matched_policy="Exact",
                    isolated_generator=remote, managed_kms=kms_binding(os.environ),
                    reuse_fixture=False, honua_compilation="native-aot")
    for key, value in expected.items():
        require(plan[key] == value, f"Wrong campaign setting {key}")
    require(plan.get("v2_ogc_work_mem_mib") == job.get("v2_ogc_work_mem_mib"), "Wrong campaign work_mem profile")
    validate_ogc_work_mem(plan)
    require_design(plan)
    require(not plan.get("smoke") and plan["corpus"]["requests"]
            and plan["generator_budget"]["cpus"] == 8 and plan["host_identity"]["logical_cpus"] >= 8,
            "Unexpected workload or CPU budget")
    for key in (*SERVERS, "postgis", "k6"):
        require(plan["images"][key]["reference"] == os.environ[key.upper() + "_IMAGE"],
                f"Wrong image reference for {key}")
    honua = plan["images"]["honua"]
    require(honua["labels"]["org.opencontainers.image.revision"] == revision
            and honua["labels"]["honua.runtime.compilation"] == "native-aot", "Wrong AOT image or source")


def plugin_identity(directory, attempt, protocol):
    key = attempt["id"]
    path = directory / key / "plugins.json"
    require(Path(key).name == key and key not in {"", ".."} and not path.parent.is_symlink()
            and not path.is_symlink(), "Invalid GeoServer plugin evidence path")
    hashes = attempt.get("artifact_sha256", {})
    if f"{key}/plugins.json" in hashes:
        require(digest(path) == hashes[f"{key}/plugins.json"], "GeoServer plugin receipt changed")
    plugins = read(path)
    versions = plugins["versions"]
    require(isinstance(versions, dict), "Invalid GeoServer plugin versions")
    release = versions.get("gs-main")
    if protocol == "gsr":
        require(versions.get("gs-gsr") == release, "GSR version mismatch")
    require(isinstance(release, str) and release in GEOSERVER_RELEASES[protocol]
            and versions.get("gs-ogcapi-features") == release
            and all(value == release for value in versions.values()), "Unexpected GeoServer release")
    # Older receipts may only have versions. If the raw inventory is present,
    # check the declaration against it and bind the exact binaries across trials.
    jars = None
    if "sha256" in plugins:
        jars = plugins["sha256"]
        require(isinstance(jars, list) and all(
            isinstance(line, str) and re.fullmatch(r"[0-9a-f]{64} [ *]/.+\.jar", line) for line in jars
        ) and validate_plugin_jars(jars, protocol == "gsr") == versions, "GeoServer JAR inventory mismatch")
        names = [Path(line).name for line in jars]
        require(all(name.endswith(f"-{release}.jar") for name in names if name.startswith("gs-")),
                "Unexpected GeoServer module release")
        jars = sorted(jars)
    return versions, jars


def verify_attempts(directory, report, order, protocol, *, allow_accounted=False):
    recorded = (allow_accounted and protocol == "ogc" and report.get("accounted") is True
                and report.get("invalid_scenarios") and report["valid"] is False and report["publishable"] is False)
    attempts = report["attempts"]
    require((report["valid"] is True or recorded) and [(a["repetition"], a["server"]) for a in attempts]
            == [(i, s) for i, servers in enumerate(order, 1) for s in servers], "Invalid attempt ledger")
    require(len({a["id"] for a in attempts}) == len(attempts), "Duplicate attempt ID")
    identities = []
    for a in attempts:
        require(Path(a["id"]).name == a["id"] and a["id"] not in {"", ".."}
                and not (directory / a["id"]).is_symlink(), "Invalid attempt ID")
        require((a["status"] == "passed" or (recorded and a["status"] == "invalid_measurements"))
                and not a.get("fairness_failures"), "Attempt failed")
        if a["server"] == "geoserver":
            identities.append(plugin_identity(directory, a, protocol))
    if identities:
        # Each ledger is checked separately. Anchor isolated and measured runs
        # to the same observer fixture, including the GSR diagnostic if retained.
        controls = [] if order == ORDER[:3] else list(directory.glob("observer-*-report.json"))
        if protocol == "gsr" and (directory / "gsr-smoke/report.json").exists():
            controls.append(directory / "gsr-smoke/report.json")
        for path in controls:
            require(not path.is_symlink() and not path.parent.is_symlink(), "Invalid GeoServer control path")
            rows = [a for a in read(path)["attempts"] if a["server"] == "geoserver"]
            require(rows, "Missing GeoServer control")
            identities.extend(plugin_identity(path.parent, a, protocol) for a in rows)
        require(all(identity == identities[0] for identity in identities), "GeoServer plugin drift across attempts")


def verify_receipts(directory, plan, observer, generator):
    scenario = plan["scenarios"][0]
    hashes, summary = set(), {}
    reports = [read(p) for p in directory.glob("isolated-*-report.json")]
    require(sorted(r["server"] for r in reports) == sorted(SERVERS), "Missing isolated evidence")
    for server in SERVERS:
        path = directory / f"calibration-{server}.json"
        receipt = read(path)
        report = next(r for r in reports if r["server"] == server)
        verify_attempts(directory, report, [[server]] * 3, plan["protocol"])
        remote = report["isolated_generator_identity"]
        require(remote == receipt["isolated_generator_identity"] and remote["boot_id"] == generator["boot_id"]
                and report["binding"] == plan["binding"] and receipt["server"] == server
                and receipt["scenario"] == scenario and receipt["local_generator_identity"] == plan["host_identity"],
                f"Unbound {server} calibration")
        samples = next(r for r in observer["scenarios"] if r["server"] == server)["samples"]
        groups = {**samples, "isolated_generator": report["scenarios"][scenario]}
        for group in GROUPS:
            require(len(receipt[group]) == 3, "Expected three calibration samples per treatment")
            for row, sample in zip(receipt[group], groups[group], strict=True):
                raw = (directory / row["raw_points"]).resolve()
                # Raw paths in upstream reports are absolute on the host that ran k6.
                # Receipts use portable paths and must identify that same file.
                relative = Path(row["raw_points"])
                require(not relative.is_absolute() and len(relative.parts) == 2
                        and raw.is_relative_to(directory) and raw.relative_to(directory) == relative
                        and Path(sample["raw_points"]).parts[-3:] == (directory.name, *relative.parts)
                        and relative.parts[0] in {a["id"] for a in (report if group == "isolated_generator"
                                                  else observer)["attempts"] if a["server"] == server}
                        and row["measurement_seconds"] == plan["measurement"]
                        and all(row[k] == sample[k] for k in ("sha256", "measurement_seconds", "throughput", "p95"))
                        and row["sha256"] not in hashes, f"Invalid or duplicate {server} {group} sample")
                hashes.add(row["sha256"])
                row["raw_points"] = str(raw)
        reasons = calibration_failures(receipt, plan["binding"])
        require(not reasons, f"{server} calibration failed: {reasons}")
        summary[server] = {"receipt_sha256": digest(path), "generator": remote}
    require(summary["honua"]["generator"] == summary["geoserver"]["generator"], "Generator drift")
    return summary


def observer_report(directory, plan):
    [observer_path] = directory.glob("observer-*-report.json")
    observer = read(observer_path)
    verify_attempts(directory, observer, ORDER[:3], plan["protocol"])
    require(observer["binding"] == plan["binding"] and observer["within_five_percent"] is True
            and sorted((r["server"], r["scenario"], r["within_five_percent"]) for r in observer["scenarios"])
            == sorted((s, plan["scenarios"][0], True) for s in SERVERS), "Observer calibration failed")
    return observer_path, observer


def require_design(plan):
    required = plan["protocol"] == "ogc" and plan.get("corpus_key") == "v2"
    require(balanced_calibration(plan) == required, "Complex OGC comparisons require within-fixture rotation")
    return required


def verify_balanced(directory, plan, generator):
    from feature_control_review import review_balanced
    _, remote, failures = review_balanced(directory, plan, generator)
    require(not failures, f"Balanced calibration failed: {failures}")
    return {server: {"receipt_sha256": digest(directory / f"calibration-{server}.json"), "generator": remote}
            for server in SERVERS}


def verify_calibration_archive(directory, plan):
    """Match the runner's copied Honua controls to the verified source receipt after relocation."""
    expected = read(directory / "calibration-honua.json")
    for group in GROUPS:
        for i, row in enumerate(expected[group]):
            filename = f"{group}-{i}-{row['sha256']}.jsonl"
            original = plan["calibration"][group][i]["raw_points"]
            require(Path(original).parts[-3:] == (directory.name, "calibration", filename)
                    and artifact_matches(directory / "calibration" / filename, row["sha256"]),
                    "Archived calibration stream changed")
            row["raw_points"] = original
    require(plan["calibration"] == expected, "Embedded calibration differs from the Honua control receipt")


def verify_calibrations(directory, plan):
    directory = directory.resolve()
    generator = read(directory / "generator-probe.json")
    if require_design(plan):
        summary = verify_balanced(directory, plan, generator)
        verify_calibration_archive(directory, plan)
    else:
        _, observer = observer_report(directory, plan)
        summary = verify_receipts(directory, plan, observer, generator)
    require(read(directory / "both-calibrations.json") == {"binding": plan["binding"], "receipts": summary},
            "Calibration receipts have changed")


def gsr_smoke(directory, plan, common):
    """Run the entire ordered-page preflight on both servers before any controls."""
    output = directory / "gsr-smoke"
    # The single short load scenario follows the mandatory full-corpus checks
    # and reverse-order probe. It is diagnostic traffic only.
    args = [*common, "--mode", "diagnostic", "--smoke", "--output", output,
            "--scenarios", plan["corpus"]["requests"][0]["id"]]
    if plan["corpus_key"] == "v2":
        args.append("--capture-gsr-page")
    run(directory, FEATURE, *args, "--prepare-only")
    smoke = read(output / "campaign.json")
    for key in ("protocol", "servers", "corpus", "images", "dataset_sha256", "effective_compose",
                "honua_profile", "isolated_generator", "generator_budget", "compression", "harness"):
        require(smoke[key] == plan[key], f"GSR diagnostic differs from comparison in {key}")
    run(directory, FEATURE, *args, "--resume")
    verify_attempts(output, read(output / "report.json"), [SERVERS], "gsr")


def campaign(directory, step, job, revision):
    scenarios = list(job["scenarios"])
    scenario = scenarios[0]
    require(Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
            == Path.cwd(), "Run from deployed campaign-tools Git root")
    require((Path("adapters/honua/init-raster.sh").stat().st_mode & 0o005) == 0o005,
            "PostGIS needs a readable executable adapters/honua/init-raster.sh (0755)")
    remote = remote_config()
    flags = [v for k, value in remote.items() for v in ("--" + k.replace("_", "-"), str(value))]
    common = ["--servers", *SERVERS, "--protocol", job["protocol"],
              "--corpus", "v2" if job["corpus"] == "v2" else "v1", "--honua-profile", "automatic-bounded",
              "--number-matched-policy", "Exact", "--compression", "identity", "--generator-cpus", "8",
              "--validation-sample-rate", "100", "--seed", "42", "--aws-kms-instance-profile", *flags]
    args = [*common, "--mode", "comparison", "--scenarios", ",".join(scenarios), "--output", directory]
    if job["corpus"] == "v2" and job["protocol"] == "ogc":
        args.append("--record-invalid-windows")
    if "v2_ogc_work_mem_mib" in job:
        args.extend(["--v2-ogc-work-mem-mib", str(job["v2_ogc_work_mem_mib"])])
    step("prepare")
    run(directory, FEATURE, *args, "--prepare-only")
    plan = read(directory / "campaign.json")
    verify_plan(plan, remote, job, revision)
    require(Path("data/small/init.sql").stat().st_mode & 0o004, "PostGIS needs readable init.sql (0644)")
    if job["corpus"] == "v2":
        require(Path("data/complex/init.sql").stat().st_mode & 0o004, "PostGIS needs readable complex init.sql")
    generator = probe(remote, plan["images"]["k6"])
    write(directory / "generator-probe.json", generator)
    if job["protocol"] == "gsr":
        step("gsr-smoke")
        gsr_smoke(directory, plan, common)
    calibration = ["--campaign", directory, "--scenarios", scenario]
    step("observer")
    run(directory, "run-observer-calibration.py", *calibration)
    if require_design(plan):
        step("verify-calibration")
        summary = verify_balanced(directory, plan, generator)
    else:
        observer_path, observer = observer_report(directory, plan)
        for server in SERVERS:
            step("isolated-" + server)
            run(directory, "run-isolated-generator.py", *calibration, *flags, "--server", server,
                "--observer-report", observer_path, "--output-calibration", directory / f"calibration-{server}.json")
        step("verify-calibration")
        summary = verify_receipts(directory, plan, observer, generator)
    write(directory / "both-calibrations.json", {"binding": plan["binding"], "receipts": summary})
    require(read(directory / "attempts.json") == [], "Unexpected previous attempts")
    require(probe(remote, plan["images"]["k6"]) == generator, "Generator drift before comparison")
    step("comparison")
    # The harness accepts one receipt. The additional GeoServer gate is mandatory above.
    try:
        run(directory, FEATURE, *args, "--resume", "--calibration", directory / "calibration-honua.json")
    finally:
        if plan.get("record_invalid_windows"):
            write(directory / "generator-probe-after.json", probe(remote, plan["images"]["k6"]))
    step("verify-comparison")
    require(probe(remote, plan["images"]["k6"]) == generator, "Generator drift after comparison")
    final = read(directory / "campaign.json")
    verify_plan(final, remote, job, revision)
    require(final["binding"] == plan["binding"] and final["calibration"]["server"] == "honua",
            "Final manifest drift")
    report = read(directory / "report.json")
    verify_attempts(directory, report, ORDER, plan["protocol"])
    require(report["publishable"] is True and not report["publication_failures"] and not report["failures"]
            and report["attempts"] == read(directory / "attempts.json")
            and all(set(a["rows"]) == set(scenarios) for a in report["attempts"])
            and sorted((p["repetition"], p["scenario"]) for p in report["paired_ratios"])
            == sorted((n, s) for n in range(1, 6) for s in scenarios), "Incomplete or failed comparison")
    for server, item in summary.items():
        require(digest(directory / f"calibration-{server}.json") == item["receipt_sha256"],
                f"{server} calibration receipt changed")


def execute(directory, job, revision):
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    state = {"step": "preflight", "runner_sha256": digest(Path(__file__))}

    def step(name, status="running", reason=None):
        state.update(step=name, status=status, utc=datetime.now(UTC).isoformat())
        if reason:
            state["reason"] = reason
        write(directory / "runner-status.json", state)
        print(state["utc"], name, status, reason or "", flush=True)

    try:
        step("preflight")
        campaign(directory, step, job, revision)
        step("complete", "passed")
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        step(state["step"], "failed", f"{type(exc).__name__}: {exc}")
        return 1
    return 0


def interrupt(*_):
    raise KeyboardInterrupt("termination requested")


def main():
    from full_suite import inventory
    jobs = {j["id"]: j for j in inventory()["jobs"] if j["runner"] == "feature"}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", choices=sorted(jobs))
    parser.add_argument("--revision", required=True, help="Expected full Honua source commit")
    parser.add_argument("--name", required=True, help="New campaign directory name under results/")
    parser.add_argument("--v2-ogc-work-mem-mib", type=int, choices=(16,),
                        help="Set PostgreSQL work_mem in MiB for both OGC v2 databases")
    args = parser.parse_args()
    job = jobs[args.job]
    if args.v2_ogc_work_mem_mib is not None:
        if job["protocol"] != "ogc" or job["corpus"] != "v2":
            parser.error("--v2-ogc-work-mem-mib requires the feature-ogc-v2 job")
        job = {**job, "v2_ogc_work_mem_mib": args.v2_ogc_work_mem_mib}
    require(re.fullmatch("[0-9a-f]{40}", args.revision), "Invalid Honua commit")
    require(re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", args.name), "Invalid campaign name")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    with (Path.home() / ".geobench-feature-campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return execute(Path.cwd() / "results" / args.name, job, args.revision)


if __name__ == "__main__":
    sys.exit(main())
