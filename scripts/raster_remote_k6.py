"""Run a WCS or coverage-export k6 workload on a separate SSH host."""

import argparse
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from generator_ssh import scp_base_args, ssh_base_args

K6_IMAGE = "grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755"
TESTS = Path(__file__).resolve().parents[1] / "src/tests"
SUPPORT_SCRIPTS = ("raster-schedule", "raster-helpers", "raster-telemetry", "wms-helpers",
                   "helpers", "deterministic", "duration-helpers")
RASTER_ENV = (
    "WCS_DURATION", "WCS_WARMUP", "WCS_VUS", "WCS_SCENARIOS", "WCS_FORMAT", "WCS_COVERAGE",
    "COG_EXPORT_DURATION", "COG_EXPORT_WARMUP", "COG_EXPORT_VUS", "COG_EXPORT_SCENARIOS",
    "COG_EXPORT_FORMAT", "RASTER_WINDOW_MODE", "HONUA_WCS_PATH", "HONUA_WCS_COVERAGE",
    "HONUA_WCS_FORMAT", "HONUA_SERVICE_NAME", "HONUA_IMAGESERVER_ID", "HONUA_COG_SERVICE_ID",
    "GEOSERVER_WCS_COVERAGE",
)


def generator_config(host, sut, image, cpus=4):
    if not re.fullmatch(r"(?:[A-Za-z0-9_][\w.-]*@)?[A-Za-z0-9][\w.-]*", host or "", re.ASCII):
        raise ValueError("use an SSH alias, hostname or user@host for the generator")
    try:
        address = ipaddress.ip_address(sut or "")
    except ValueError:
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", sut or "", re.ASCII)
                or sut.rstrip(".").lower().split(".")[-1] == "localhost"):
            raise ValueError("use the SUT hostname or private network address reachable from the generator") from None
    else:
        if address.is_loopback or address.is_unspecified:
            raise ValueError("the generator requires a reachable SUT address")
        if address.version == 6:
            sut = f"[{address.compressed}]"
    if not re.fullmatch(r"[A-Za-z0-9][\w./:-]*@sha256:[0-9a-f]{64}", image):
        raise ValueError("isolated raster measurements require a digest-pinned K6_IMAGE")
    if not re.fullmatch(r"[1-9][0-9]*", str(cpus)):
        raise ValueError("generator CPU quota must be a positive integer")
    return {"mode": "ssh", "generator_host": host, "sut_host": sut, "k6_image": image,
            "cpus": int(cpus), "memory_bytes": 4 * 1024**3}


def copy_summary(scp, source, output):
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        copy = Path(temp) / "summary.json"
        subprocess.run([*scp, source, str(copy)], check=True, timeout=120)
        summary = json.loads(copy.read_bytes())
        if not isinstance(summary, dict) or not isinstance(summary.get("metrics"), dict) or not summary["metrics"]:
            raise ValueError("remote k6 summary has no metrics")
        copy.replace(output)


def run(args, config):
    host = config["generator_host"]
    ssh = [*ssh_base_args({}), "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", host]
    scp = scp_base_args({})
    engine = ["docker", "info", "--format", "{{.ID}}"]
    local_engine = subprocess.check_output(engine, text=True, timeout=30).strip()
    local_boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    inspect_image = shlex.join(["docker", "image", "inspect", "--format", "{{.Id}}", config["k6_image"]])
    probe = ("cat /proc/sys/kernel/random/boot_id && docker info --format '{{.ID}} {{.NCPU}}' && "
             f"id -u && id -g && {inspect_image}")
    boot, engine_info, uid, gid, image_id = subprocess.check_output([*ssh, probe], text=True, timeout=30).splitlines()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("generator image ID is missing")
    remote_engine, cpu_count = engine_info.split()
    if not all((boot, remote_engine, local_engine, local_boot)) or boot == local_boot or remote_engine == local_engine:
        raise ValueError("isolated generator requires a separate host and Docker engine")
    if not uid.isdigit() or not gid.isdigit():
        raise ValueError("SSH user identity unavailable")
    if not cpu_count.isdigit() or int(cpu_count) < config["cpus"]:
        raise ValueError("generator engine has fewer CPUs than the requested quota")
    if args.output.exists():
        raise ValueError(f"summary path already exists: {args.output}")
    name = f"geobench-raster-{uuid.uuid4().hex}"
    stage = f"/tmp/{name}"
    endpoint = f"http://{config['sut_host']}:{args.sut_port}"
    env = {key: os.environ[key] for key in RASTER_ENV if os.environ.get(key)}
    env.update({"SERVER": args.server, args.server.upper() + "_URL": endpoint})
    container = ["docker", "run", "--rm", "--pull=never", "--name", name, "--user", f"{uid}:{gid}",
                 f"--cpus={config['cpus']}", f"--memory={config['memory_bytes']}",
                 "-v", f"{stage}/tests:/tests:ro", "-v", f"{stage}/results:/results", config["k6_image"], "run"]
    workload = []
    for key, value in env.items():
        workload.extend(["--env", f"{key}={value}"])
    workload.extend(["--tag", f"server={args.server}", "--tag", f"test={args.suite}", "--tag", f"run={args.run}",
                     "--quiet", f"/tests/{args.suite}.js"])
    receipt = {**config, "endpoint": endpoint, "sut_boot_id": local_boot, "generator_boot_id": boot,
               "sut_docker_id": local_engine, "generator_docker_id": remote_engine, "generator_engine_cpus": int(cpu_count),
               "image_id": image_id}
    receipts = args.output.parent / "generators"
    receipts.mkdir(exist_ok=True)
    # Restrict each transfer and its cleanup to this invocation's private directory.
    subprocess.run([*ssh, f"mkdir -m 700 {stage}"], check=True, timeout=30)
    status = None
    try:
        subprocess.run([*ssh, f"mkdir {stage}/tests {stage}/results"], check=True, timeout=30)
        sources = [str(TESTS / (script + ".js")) for script in (args.suite, *SUPPORT_SCRIPTS)]
        subprocess.run([*scp, *sources, f"{host}:{stage}/tests/"], check=True, timeout=60)
        route_check = [*container, "--max-redirects", "0", "--env", "GEOBENCH_RASTER_ROUTE_PROBE=1", *workload]
        subprocess.run([*ssh, shlex.join(route_check)], check=True, timeout=60)
        receipt["route_probe"] = {"passed": True, "verified_requests": 1, "server": args.server, "suite": args.suite}
        (receipts / args.output.name).write_text(json.dumps(receipt, indent=2) + "\n")
        command = [*container, "--summary-trend-stats", "avg,min,med,max,p(90),p(95),p(99)",
                   "--summary-export", "/results/summary.json", *workload]
        k6_status = subprocess.run([*ssh, shlex.join(command)], check=False).returncode
        try:
            copy_summary(scp, f"{host}:{stage}/results/summary.json", args.output)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            if not k6_status:
                raise
            print(f"failed to collect summary after k6 exited with {k6_status}: {exc}", file=sys.stderr)
        status = k6_status
        return k6_status
    finally:
        try:
            subprocess.run([*ssh, f"docker rm -f {name} >/dev/null 2>&1 || true; rm -rf -- {stage}"],
                           check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            if status == 0:
                raise
            print(f"isolated raster k6 cleanup also failed: {exc}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("image", help="validate generator configuration and print its pinned image")
    workload = commands.add_parser("run", help="stage and run the selected workload")
    workload.add_argument("--server", choices=("honua", "geoserver"), required=True)
    workload.add_argument("--suite", choices=("cog-export", "wcs"), required=True)
    workload.add_argument("--run", type=int, required=True)
    workload.add_argument("--sut-port", type=int, required=True)
    workload.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = generator_config(os.environ.get("GEOBENCH_RASTER_GENERATOR_HOST"),
                                  os.environ.get("GEOBENCH_RASTER_SUT_HOST"), os.environ.get("K6_IMAGE") or K6_IMAGE,
                                  os.environ.get("GEOBENCH_RASTER_GENERATOR_CPUS") or 4)
        if args.command == "image":
            print(config["k6_image"])
            return 0
        if args.run < 1 or not 1 <= args.sut_port <= 65535:
            workload.error("invalid run number or SUT port")
        return run(args, config)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"isolated raster k6 failed: {exc}", file=sys.stderr)
        return exc.returncode if isinstance(exc, subprocess.CalledProcessError) else 1


if __name__ == "__main__":
    raise SystemExit(main())
