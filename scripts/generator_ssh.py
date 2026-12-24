"""OpenSSH transport, identity checks and workload staging for isolated generators."""

import hashlib
import ipaddress
import json
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from point_query_evidence import generator_env, query_env

K6_IMAGE = "grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755"
TESTS = Path(__file__).resolve().parents[1] / "src/tests"


def ssh_base_args(remote):
    args = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if remote.get("ssh_port"):
        args.extend(["-p", str(remote["ssh_port"])])
    if remote.get("ssh_key"):
        args.extend(["-i", str(remote["ssh_key"])])
    return args


def scp_base_args(remote):
    args = ["scp", "-q", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if remote.get("ssh_port"):
        args.extend(["-P", str(remote["ssh_port"])])
    if remote.get("ssh_key"):
        args.extend(["-i", str(remote["ssh_key"])])
    return args


def generator_host_config(host, sut, cpus=4):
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
    if not re.fullmatch(r"[1-9][0-9]*", str(cpus)):
        raise ValueError("generator CPU quota must be a positive integer")
    return {"mode": "ssh", "generator_host": host, "sut_host": sut,
            "cpus": int(cpus), "memory_bytes": 4 * 1024**3}


def generator_config(host, sut, image, cpus=4):
    if not re.fullmatch(r"[A-Za-z0-9][\w./:-]*@sha256:[0-9a-f]{64}", image):
        raise ValueError("isolated measurements require a digest-pinned K6_IMAGE")
    return {**generator_host_config(host, sut, cpus), "k6_image": image}


def copy_verified(ssh, scp, source, output, *, k6_status, summary=False):
    """Publish only a complete, byte-identical copy, without replacing prior evidence."""
    # Success and threshold failures are completed runs. After an SSH disconnect
    # or abort, even matching hashes may only describe a still-growing prefix.
    if type(k6_status) is not int or k6_status not in (0, 99):
        raise ValueError(f"{output.name}: unconfirmed generator completion (exit {k6_status})")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        copy = Path(temp) / output.name
        subprocess.run([*scp, f"{ssh[-1]}:{source}", str(copy)], check=True, timeout=120)
        checksum = subprocess.check_output([*ssh, f"sha256sum < {shlex.quote(source)}"], text=True, timeout=60)
        with copy.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if not re.fullmatch(rf"{digest}  -\n?", checksum):
            raise ValueError(f"{output.name}: generator transfer mismatch")
        if summary:
            data = json.loads(copy.read_bytes())
            if not isinstance(data, dict) or not isinstance(data.get("metrics"), dict) or not data["metrics"]:
                raise ValueError("remote k6 summary has no metrics")
        output.hardlink_to(copy)
        return digest


def cleanup_generator(ssh, name, pending, successful):
    """Stop our container even on interruption. Keep uncollected evidence on the generator."""
    command = f"docker rm -f {name} >/dev/null 2>&1 || true"
    if pending is None:
        command += f"; rm -rf -- /tmp/{name}"
    else:
        print(f"{pending.name}: retaining generator scratch /tmp/{name}", file=sys.stderr)
    try:
        subprocess.run([*ssh, command], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        if successful:
            raise
        print(f"isolated k6 cleanup also failed for {name}", file=sys.stderr)


def probe_generator(config):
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
    receipt = {**config, "sut_boot_id": local_boot, "generator_boot_id": boot,
               "sut_docker_id": local_engine, "generator_docker_id": remote_engine, "generator_engine_cpus": int(cpu_count),
               "image_id": image_id}
    return ssh, scp, receipt, f"{uid}:{gid}"


def run_k6(config, output, server, suite, run, port, env, support_scripts, *, route_probe=False, monitor=None):
    host = config["generator_host"]
    ssh, scp, receipt, uid_gid = probe_generator(config)
    if output.exists() or output.is_symlink():
        raise ValueError(f"summary path already exists: {output}")
    name = f"geobench-k6-{uuid.uuid4().hex}"
    stage = f"/tmp/{name}"
    endpoint = f"http://{config['sut_host']}:{port}"
    env.update({"SERVER": server, server.upper() + "_URL": endpoint})
    container = ["docker", "run", "--rm", "--pull=never", "--name", name, "--user", uid_gid,
                 f"--cpus={config['cpus']}", f"--memory={config['memory_bytes']}",
                 "-v", f"{stage}/tests:/tests:ro", "-v", f"{stage}/results:/results", config["k6_image"], "run"]
    workload = []
    for key, value in env.items():
        workload.extend(["--env", f"{key}={value}"])
    workload.extend(["--tag", f"server={server}", "--tag", f"test={suite}", "--tag", f"run={run}",
                     "--quiet", f"/tests/{suite}.js"])
    receipt.update(server=server, suite=suite, run=run, endpoint=endpoint)
    if query_env(suite):
        receipt["point_query_env"] = generator_env(suite, env)
    if suite in ("wmts", "mvt-tiles"):
        from tile_evidence import tile_env

        receipt["tile_env"] = tile_env(suite, env)
    receipts = output.parent / "generators"
    receipts.mkdir(exist_ok=True)
    receipt_path = receipts / output.name
    if receipt_path.exists() or receipt_path.is_symlink():
        raise ValueError(f"generator receipt already exists: {receipt_path}")
    # Restrict each transfer and its cleanup to this invocation's private directory.
    subprocess.run([*ssh, f"mkdir -m 700 {stage}"], check=True, timeout=30)
    status = None
    pending = None
    try:
        subprocess.run([*ssh, f"mkdir {stage}/tests {stage}/results"], check=True, timeout=30)
        sources = [str(TESTS / (script + ".js")) for script in (suite, *support_scripts)]
        if env.get("GEOBENCH_POINT_FIXTURE_SHA256"):
            sources.extend(str(TESTS / name) for name in ("point-counts.bin", "point-positions.bin"))
        subprocess.run([*scp, *sources, f"{host}:{stage}/tests/"], check=True, timeout=60)
        if route_probe:
            route_check = [*container, "--max-redirects", "0", "--env", "GEOBENCH_RASTER_ROUTE_PROBE=1", *workload]
            subprocess.run([*ssh, shlex.join(route_check)], check=True, timeout=60)
            receipt["route_probe"] = {"passed": True, "verified_requests": 1, "server": server, "suite": suite}
            receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
        command = [*container, "--summary-trend-stats", "avg,min,med,max,p(90),p(95),p(99)",
                   "--summary-export", "/results/summary.json", *workload]
        pending = output
        if monitor:
            command[len(container):len(container)] = ["--max-redirects", "0"]
            k6_status, receipt["utilization"] = monitor(ssh, name, command, config["cpus"])
        else:
            k6_status = subprocess.run([*ssh, shlex.join(command)], check=False).returncode
        digest = None
        try:
            digest = copy_verified(ssh, scp, f"{stage}/results/summary.json", output,
                                   k6_status=k6_status, summary=True)
            pending = None
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            if not k6_status:
                raise
            print(f"failed to collect summary after k6 exited with {k6_status}: {exc}", file=sys.stderr)
        if monitor or route_probe:
            receipt["k6_status"] = k6_status
            if digest is not None:
                receipt["summary_sha256"] = digest
            receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
            if monitor and not k6_status and not receipt["utilization"]["samples"]:
                raise ValueError("no valid generator utilization samples")
        status = k6_status
        return k6_status
    finally:
        cleanup_generator(ssh, name, pending, status == 0)
