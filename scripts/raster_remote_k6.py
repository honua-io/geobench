"""Run a WCS or coverage-export k6 workload on a separate SSH host."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from generator_ssh import K6_IMAGE, TESTS, generator_config, run_k6

__all__ = ["K6_IMAGE", "TESTS", "generator_config", "main", "run"]

SUPPORT_SCRIPTS = ("raster-schedule", "raster-helpers", "raster-telemetry", "wms-helpers",
                   "helpers", "point-counts", "deterministic", "duration-helpers",
                   "explicit-errors", "response-outcome")
RASTER_ENV = (
    "WCS_DURATION", "WCS_WARMUP", "WCS_VUS", "WCS_SCENARIOS", "WCS_FORMAT", "WCS_COVERAGE",
    "COG_EXPORT_DURATION", "COG_EXPORT_WARMUP", "COG_EXPORT_VUS", "COG_EXPORT_SCENARIOS",
    "COG_EXPORT_FORMAT", "RASTER_WINDOW_MODE", "RASTER_TIMEOUT_SECONDS", "HONUA_WCS_PATH", "HONUA_WCS_COVERAGE",
    "HONUA_WCS_FORMAT", "HONUA_SERVICE_NAME", "HONUA_IMAGESERVER_ID", "HONUA_COG_SERVICE_ID",
    "GEOSERVER_WCS_COVERAGE",
)


def preflight_digests(args, selected):
    """Bind every deterministic TIFF to its decoded response from this server."""
    path = args.output.parent / f"{args.server}-response-shapes.json"
    shapes = json.loads(path.read_bytes())
    if shapes.get("server") != args.server:
        raise ValueError(f"wrong server in {path}")
    digests = {}
    for row in shapes.get("entries", []):
        if row.get("suite") != args.suite:
            continue
        name, digest = row.get("request"), row.get("sha256")
        if (name not in selected or name in digests or row.get("status") != 200
                or row.get("window_mode") != "aligned" or row.get("image_format") != "tiff"
                or row.get("raster_header_valid") is not True
                or (row.get("decoded_pixels") or {}).get("status") != "decoded"
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError(f"invalid aligned {args.suite}/{name} preflight in {path}")
        digests[name] = digest
    if sorted(digests) != sorted(selected) or not digests:
        raise ValueError(f"missing or duplicate aligned {args.suite} preflight in {path}")
    return digests


def run(args, config):
    env = {key: os.environ[key] for key in RASTER_ENV if os.environ.get(key)}
    if env.get("RASTER_WINDOW_MODE") == "aligned" and (
            args.suite == "wcs" or env.get("COG_EXPORT_FORMAT", "png").lower() in {"tiff", "geotiff"}):
        scenarios = (env.get("WCS_SCENARIOS", "small,medium,large") if args.suite == "wcs"
                     else env.get("COG_EXPORT_SCENARIOS", "small,medium,large,hd512"))
        digests = preflight_digests(args, [s.strip() for s in scenarios.split(",") if s.strip()])
        config = {**config, "raster_body_sha256": digests}
        env["GEOBENCH_RASTER_BODY_SHA256"] = json.dumps(digests, separators=(",", ":"))
    return run_k6(config, args.output, args.server, args.suite, args.run, args.sut_port, env,
                  SUPPORT_SCRIPTS, route_probe=True)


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
