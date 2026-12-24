"""Run an anonymous, read-only GeoBench workload on a separate SSH load generator."""

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from benchmark_config import KNOWN_TRACKS, supports_test
from generator_ssh import K6_IMAGE, generator_config, probe_generator, run_k6

SUPPORT_SCRIPTS = ("helpers", "point-counts", "deterministic", "duration-helpers", "wms-helpers",
                   "wfs-helpers", "geoservices-helpers", "raster-helpers", "map-samples", "tile-samples",
                   "explicit-errors", "response-outcome", "feature-lookup", "fixture-lookup",
                   "lookup-outcome")
READ_ONLY = KNOWN_TRACKS - {"mixed-read-write", "rbac-rls", "wcs", "cog-export"}


def workload_env(flags):
    """Preserve the harness's workload parameters, without auth or host overrides."""
    if flags[:1] == ["--"]:
        flags = flags[1:]
    if len(flags) % 2 or any(flag != "--env" for flag in flags[::2]):
        raise ValueError("expected pairs of --env NAME=value")
    env = {}
    for pair in flags[1::2]:
        key, sep, value = pair.partition("=")
        if not re.fullmatch("[A-Z][A-Z0-9_]*", key) or not sep or key.startswith("K6_"):
            raise ValueError("invalid workload environment flag")
        if (key.startswith(("RBAC_", "RLS_", "MIXED_RW_", "AUTH_"))
                or key.endswith(("_URL", "_KEY", "_TOKEN", "_PASSWORD", "_SECRET")) or key == "SERVER"):
            continue
        env[key] = value
    return env


def sample_stats(line, cpus, elapsed):
    # Docker expresses CPU as a percentage of one logical CPU. Memory is
    # already relative to the container limit.
    match = re.fullmatch(r"(\d+(?:\.\d+)?)% (\d+(?:\.\d+)?)%", line.strip())
    if not match:
        raise ValueError("invalid Docker CPU/memory sample")
    return {"elapsed_seconds": round(elapsed, 3), "cpu_percent": float(match[1]) / cpus,
            "memory_percent": float(match[2])}


def monitor(ssh, name, command, cpus):
    samples = []
    start = time.monotonic()
    probe = shlex.join(["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}} {{.MemPerc}}", name])
    with subprocess.Popen([*ssh, shlex.join(command)]) as k6:
        while True:
            try:
                k6.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                pass
            stats = subprocess.run([*ssh, probe], check=False, capture_output=True, text=True, timeout=20)
            if k6.poll() is not None:  # --rm may remove the container during docker stats
                break
            try:
                stats.check_returncode()
                samples.append(sample_stats(stats.stdout, cpus, time.monotonic() - start))
            except (ValueError, subprocess.CalledProcessError):
                # A --rm container can vanish just before the final SSH status arrives.
                try:
                    k6.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    raise ValueError("generator CPU/memory sampling failed") from None
                break
    peak_cpu = max((s["cpu_percent"] for s in samples), default=0)
    peak_memory = max((s["memory_percent"] for s in samples), default=0)
    return k6.returncode, {"samples": samples, "peak_cpu_percent": peak_cpu, "peak_memory_percent": peak_memory,
                           "saturated": not samples or max(peak_cpu, peak_memory) >= 90}


def seal_log(output):
    """Bind the complete tee capture to the generator's original summary receipt."""
    if output.suffix != ".json":
        raise ValueError("expected a k6 summary JSON path")
    path = output.parent / "generators" / output.name
    receipt = json.loads(path.read_bytes())
    if not isinstance(receipt, dict) or type(receipt.get("k6_status")) is not int or receipt["k6_status"] != 0:
        raise ValueError("missing successful k6 status in generator receipt")
    if "log_sha256" in receipt:
        raise ValueError("generator receipt already has a log digest")
    with output.open("rb") as summary:
        if receipt.get("summary_sha256") != hashlib.file_digest(summary, "sha256").hexdigest():
            raise ValueError("k6 summary digest does not match generator receipt")
    with output.with_suffix(".log").open("rb") as log:
        if not os.fstat(log.fileno()).st_size:
            raise ValueError("empty k6 log")
        receipt["log_sha256"] = hashlib.file_digest(log, "sha256").hexdigest()
    # Preserve the original receipt if writing the updated one fails.
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")
        staged.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("metadata", help="verify isolation and report generator identity")
    seal = commands.add_parser("seal-log", help="record the completed k6 log digest")
    seal.add_argument("--output", type=Path, required=True)
    run = commands.add_parser("run")
    run.add_argument("--server", choices=("honua", "geoserver", "qgis"), required=True)
    run.add_argument("--suite", choices=sorted(READ_ONLY), required=True)
    run.add_argument("--port", type=int, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("flags", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        if args.command == "seal-log":
            seal_log(args.output)
            return 0
        config = generator_config(os.getenv("GEOBENCH_GENERATOR_HOST"), os.getenv("GEOBENCH_SUT_HOST"),
                                  os.getenv("K6_IMAGE") or K6_IMAGE, os.getenv("GEOBENCH_GENERATOR_CPUS") or 4)
        if args.command == "metadata":
            print(json.dumps(probe_generator(config)[2]))
            return 0
        match = re.fullmatch(rf"{args.server}-{args.suite}-run([1-9][0-9]*)\.json", args.output.name)
        if not match or not 1 <= args.port <= 65535:
            raise ValueError("invalid result filename or SUT port")
        env = workload_env(args.flags)
        if not supports_test(args.server, args.suite, env.get("GEOSERVER_GSR_ENABLED") == "1"):
            raise ValueError("unsupported server/workload combination")
        return run_k6(config, args.output, args.server, args.suite, int(match[1]), args.port, env,
                      SUPPORT_SCRIPTS, monitor=monitor)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"isolated k6 failed: {exc}", file=sys.stderr)
        return exc.returncode if isinstance(exc, subprocess.CalledProcessError) else 1


if __name__ == "__main__":
    raise SystemExit(main())
