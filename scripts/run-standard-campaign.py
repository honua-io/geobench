#!/usr/bin/env python3
"""Launch one group of the standard comparison matrix on an isolated SUT.

Execute smoke, calibration, then benchmark in distinct stages. Keep the output
of all three stages, including failed attempts. The benchmark stage does not
establish publication eligibility.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from full_suite_plan import PLAN, REPETITIONS, ROOT, benchmark_job, inventory, require


def plan(phase, campaign, tracks):
    jobs = {j["track"]: j for j in inventory()["jobs"] if j["runner"] == "benchmark"}
    require(tracks and set(tracks) <= jobs.keys() and len(set(tracks)) == len(tracks),
            "select distinct standard comparison tracks")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", campaign), "invalid campaign label")
    calibration = PLAN["benchmark"]["calibration"]
    selected = [jobs[track] for track in tracks]
    if phase == "calibration":
        selected = [benchmark_job(track, calibration[track]) for track in tracks if track in calibration]
        require(selected, "no calibration targets selected")
    base = {}
    for job in selected:
        for key, value in job["env"].items():
            if key not in {"TESTS", "GEOSERVER_GSR_ENABLED", "GEOBENCH_GENERATOR_HOST", "GEOBENCH_SUT_HOST"}:
                require(base.setdefault(key, value) == value, f"inconsistent {key}")
        require(job["argv"] == selected[0]["argv"] and job["orders"] == selected[0]["orders"],
                "incompatible job invocation")
    base["TESTS"] = " ".join(job["track"] for job in selected)
    base["GEOSERVER_GSR_ENABLED"] = max(job["env"]["GEOSERVER_GSR_ENABLED"] for job in selected)
    if phase == "smoke":
        for key in base:
            if key.endswith("_DURATION"):
                base[key] = "5s"
            elif key.endswith("_WARMUP"):
                base[key] = "3s"
    count = {"smoke": 1, "benchmark": REPETITIONS, "calibration": 3}[phase]
    for i in range(count):
        quotas = [4, 8] if phase == "calibration" else [PLAN["generator_cpus"]]
        for cpus in quotas[::-1] if i % 2 else quotas:
            label = f"{campaign}-{phase}-{cpus}cpu-{i+1}"
            env = dict(base, GEOBENCH_GENERATOR_CPUS=str(cpus), RESULT_TIMESTAMP=label,
                       SERVERS=" ".join(selected[0]["orders"][i]))
            yield {"argv": selected[0]["argv"], "env": env}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("calibration", "benchmark", "smoke"), required=True)
    parser.add_argument("--campaign", required=True, help="unique label within results/")
    parser.add_argument("--tracks", nargs="+", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        runs = list(plan(args.phase, args.campaign, args.tracks))
        if args.dry_run:
            print(json.dumps(runs, indent=2))
            return 0
        for key in ("GEOBENCH_GENERATOR_HOST", "GEOBENCH_SUT_HOST"):
            require(os.getenv(key), f"{key} is required")
        for job in runs:
            directory = ROOT / "results" / job["env"]["RESULT_TIMESTAMP"]
            require(not directory.exists(), f"already exists: {directory}")
        for job in runs:
            print(json.dumps(job), flush=True)
            subprocess.run(["bash", *job["argv"]], env=os.environ | job["env"], cwd=ROOT, check=True)
        if args.phase == "calibration":
            path = Path(__file__).with_name("compare-benchmark-calibration.py")
            command = [sys.executable, str(path)]
            for option, cpus in (("--four", 4), ("--eight", 8)):
                command.extend([option, *(f"results/{args.campaign}-calibration-{cpus}cpu-{i}" for i in range(1, 4))])
            command.extend(["--output", f"results/{args.campaign}-calibration.json"])
            subprocess.run(command, cwd=ROOT, check=True)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"standard campaign failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
