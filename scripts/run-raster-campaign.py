"""Run counterbalanced Honua and GeoServer WCS/export pairs with fresh stacks."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from raster_remote_k6 import K6_IMAGE, generator_config

ROOT = Path(__file__).resolve().parents[1]


def positive(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def make_manifest(args):
    pairs = []
    for pair in range(1, args.repetitions + 1):
        levels = list(enumerate(args.vus))
        if pair % 2 == 0:
            levels.reverse()
        for index, vus in levels:
            servers = ["honua", "geoserver"]
            if (pair + index) % 2 == 0:
                servers.reverse()
            pairs.append({
                "profile": args.profile,
                "vus": vus,
                "pair": pair,
                "servers": servers,
                "results_dir": f"{args.campaign}-r{pair}-vu{vus}",
            })
    source = os.environ.get("GEOBENCH_RASTER_PATH")
    digest = None
    if source:
        with Path(source).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "campaign": args.campaign,
        "source_sha256": digest,
        "postgis_log_min_duration_statement": os.environ.get("POSTGIS_LOG_MIN_DURATION_STATEMENT") or "-1",
        "window_mode": args.window_mode,
        "warmup_seconds": args.warmup,
        "scenario_seconds": args.duration,
        "timeout_seconds": args.timeout,
        "separate_drain": True,
        "scenarios": {"wcs": args.wcs, "cog-export": args.export},
        "pairs": pairs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", required=True, help="unique name for manifest and result directories")
    parser.add_argument("--profile", default="baseline")
    parser.add_argument("--window-mode", choices=("moving", "aligned"),
                        default=os.environ.get("RASTER_WINDOW_MODE") or "moving")
    parser.add_argument("--repetitions", type=positive, default=5)
    parser.add_argument("--vus", nargs="+", type=positive, default=[1, 4])
    parser.add_argument("--duration", type=positive, default=30, help="measured seconds per scenario")
    parser.add_argument("--timeout", type=positive, default=60, help="HTTP timeout and drain interval in seconds")
    parser.add_argument("--keep-going", action="store_true", help="finish remaining pairs after a harness failure, then exit nonzero")
    parser.add_argument("--warmup", type=positive, default=15, help="seconds per product")
    parser.add_argument("--wcs", nargs="+", default=["small", "medium", "large", "native256"])
    parser.add_argument("--export", nargs="+", default=["medium", "hd512", "native256"])
    parser.add_argument("--generator-host", default=os.environ.get("GEOBENCH_RASTER_GENERATOR_HOST"),
                        help="run timed k6 on a separate host using its SSH alias or user@host")
    parser.add_argument("--sut-host", default=os.environ.get("GEOBENCH_RASTER_SUT_HOST"),
                        help="address of the Docker server reachable from the generator")
    parser.add_argument("--generator-cpus", type=positive, default=os.environ.get("GEOBENCH_RASTER_GENERATOR_CPUS") or None,
                        help="remote k6 CPU quota for each product (default 4)")
    parser.add_argument("--only", help="run one planned pair, for example r2-vu4")
    parser.add_argument("--plan", action="store_true", help="print the manifest without starting a stack")
    parser.add_argument("--lock-command", help="optional executable that takes a lock and runs its arguments")
    args = parser.parse_args()
    if args.timeout > 60:
        parser.error("--timeout must be between 1 and 60 seconds")
    if args.window_mode not in ("moving", "aligned"):
        parser.error("RASTER_WINDOW_MODE must be moving or aligned")
    if not re.fullmatch("[a-z0-9][a-z0-9-]*", args.campaign):
        parser.error("campaign names use lowercase letters, digits and hyphens")
    if len(set(args.vus)) != len(args.vus):
        parser.error("each concurrency level must be unique")
    for selected, choices in ((args.wcs, {"small", "medium", "large", "native256", "source16", "source384"}),
                              (args.export, {"small", "medium", "large", "hd512", "native256"})):
        if len(set(selected)) != len(selected) or set(selected) - choices:
            parser.error(f"expected distinct scenarios from {sorted(choices)}")
    manifest = make_manifest(args)
    if args.generator_host or args.sut_host or args.generator_cpus:
        try:
            manifest["generator"] = generator_config(args.generator_host, args.sut_host,
                                                     os.environ.get("K6_IMAGE") or K6_IMAGE, args.generator_cpus or 4)
        except ValueError as exc:
            parser.error(str(exc))
    pairs = [row for row in manifest["pairs"]
             if not args.only or args.only == f"r{row['pair']}-vu{row['vus']}"]
    if not pairs:
        parser.error("--only must identify a planned pair")
    content = json.dumps(manifest, indent=2) + "\n"
    if args.plan:
        print(content, end="")
        return 0
    results = ROOT / "results"
    results.mkdir(exist_ok=True)
    path = results / f"{args.campaign}-manifest.json"
    try:
        with path.open("x") as handle:
            handle.write(content)
    except FileExistsError:
        if path.read_text() != content:
            parser.error(f"campaign plan differs from {path}")
    status = 0
    for row in pairs:
        name = row["results_dir"]
        dest = results / name
        try:
            dest.mkdir()
        except FileExistsError:
            parser.error(f"{dest} exists. Select an unstarted block with --only or use a fresh campaign name.")
        env = os.environ.copy()
        if env.get("GEOBENCH_RASTER_PATH"):
            env["GEOBENCH_RASTER_PATH"] = str(Path(env["GEOBENCH_RASTER_PATH"]).resolve())
        env.update(
            COMPOSE_PROJECT_NAME=f"gb-{name}", RESULT_TIMESTAMP=name, BENCHMARK_MODE="",
            SERVERS=" ".join(row["servers"]), TESTS="wcs cog-export", RUNS="1",
            AUDIT_SHAPES="1", DIAGNOSTICS="1", STRICT_EQUAL_DB_BUDGET="1",
            STRICT_PAYLOAD_COMPARABLE="1", CONTINUE_ON_K6_FAILURE="1", RESUME_EXISTING="0",
            WCS_SCENARIOS=",".join(args.wcs), COG_EXPORT_SCENARIOS=",".join(args.export),
            COG_EXPORT_FORMAT="geotiff", RASTER_WINDOW_MODE=args.window_mode, RASTER_TIMEOUT_SECONDS=str(args.timeout),
            POSTGIS_LOG_MIN_DURATION_STATEMENT=manifest["postgis_log_min_duration_statement"],
        )
        if "generator" in manifest:
            env.update(GEOBENCH_RASTER_GENERATOR_HOST=args.generator_host, GEOBENCH_RASTER_SUT_HOST=args.sut_host,
                       GEOBENCH_RASTER_GENERATOR_CPUS=str(manifest["generator"]["cpus"]),
                       K6_IMAGE=manifest["generator"]["k6_image"])
        for suite in ("WCS", "COG_EXPORT"):
            env[f"{suite}_VUS"] = str(row["vus"])
            env[f"{suite}_WARMUP"] = f"{args.warmup}s"
            env[f"{suite}_DURATION"] = f"{args.duration}s"
        command = [str(ROOT / "scripts/run-benchmark.sh")]
        if args.lock_command:
            command.insert(0, args.lock_command)
        log = dest / "orchestrator.log"
        print(f"{name}  {' → '.join(row['servers'])}  {log}", flush=True)
        with log.open("x") as output:
            run = subprocess.run(command, check=False, cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT)
        if run.returncode:
            status = run.returncode
            if not args.keep_going:
                break
    return status


if __name__ == "__main__":
    raise SystemExit(main())
