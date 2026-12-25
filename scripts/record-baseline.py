#!/usr/bin/env python3
"""Record the regression baseline from several complete campaigns of one image and one harness commit.

Hosted runners differ in speed by CPU model. The file holds the median of the
campaigns on each model, and the median of all campaigns for any other model.
Each campaign is one workflow run:

  python3 scripts/record-baseline.py --release-tag candidate-1234567 \\
      --campaign <workflow run id>=<artifact directory> \\
      --campaign ... --output results/baselines/honua-baseline.json

The regression check never needs to pass first. The new file takes effect only
through a reviewed pull request.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE
from regression_metrics import (
    campaign_medians,
    campaign_statistics,
    cold_start_statistics,
    cpu_medians,
    validate_results_complete,
)

SERVER = "honua"
TESTS = ["attribute-filter", "spatial-bbox", "concurrent"]
RUNS_PER_CAMPAIGN = 3
# Two unusually fast or slow machines cannot move the median of five.
MINIMUM_CAMPAIGNS = 5


def campaign_argument(text):
    run_id, separator, directory = text.partition("=")
    if not separator or not run_id.isdecimal() or not Path(directory).is_dir():
        raise argparse.ArgumentTypeError("expected <workflow run id>=<artifact directory>")
    return run_id, Path(directory)


def campaign_setup(directory):
    """Return everything that has to be equal in all campaigns of one baseline."""
    runtime = json.loads((directory / f"{SERVER}-runtime.json").read_text())
    metadata = json.loads((directory / "benchmark-metadata.json").read_text())
    if runtime["geobench_dirty"] is not False:
        raise ValueError("the harness had uncommitted changes")
    if metadata["runs"] != RUNS_PER_CAMPAIGN or set(metadata["tests"]) != set(TESTS):
        raise ValueError("not a default regression campaign")
    return {"harness_commit": runtime["geobench_commit"], "dataset_sha256": runtime["dataset_sha256"],
            "image": metadata["server_images"][SERVER],
            "service_images": {name: service["image_id"] for name, service in runtime["services"].items()},
            "metadata": {key: value for key, value in metadata.items() if key != "run_nonce"}}


def record_campaign(run_id, directory):
    cold_start = directory / f"{SERVER}-cold-start.json"
    if failures := validate_results_complete(directory, SERVER, TESTS, RUNS_PER_CAMPAIGN, cold_start):
        raise ValueError("; ".join(failures))
    runtime = json.loads((directory / f"{SERVER}-runtime.json").read_text())
    if not runtime["host"]["cpu_model"]:
        raise ValueError("no CPU model recorded")
    return {"workflow_run": run_id, "measured_at": runtime["captured_at"], "cpu_model": runtime["host"]["cpu_model"],
            "metrics": campaign_statistics(directory, SERVER, TESTS), "cold_start": cold_start_statistics(cold_start)}


def record_baseline(campaigns, release_tag):
    if len(campaigns) < MINIMUM_CAMPAIGNS or len(campaigns) % 2 == 0:
        raise ValueError(f"a baseline needs an odd number of campaigns, at least {MINIMUM_CAMPAIGNS}")
    if len({run_id for run_id, _ in campaigns}) != len(campaigns):
        raise ValueError("a workflow run is listed twice")
    setups, recorded = [], []
    for run_id, directory in campaigns:
        try:
            setups.append(campaign_setup(directory))
            recorded.append(record_campaign(run_id, directory))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"run {run_id}: {exc}") from exc
    if differing := {key for setup in setups for key in setup if setup[key] != setups[0][key]}:
        raise ValueError(f"the campaigns differ in {', '.join(sorted(differing))}")
    return {"valid": True, BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE, "server": SERVER, "release_tag": release_tag,
            "image": setups[0]["image"], "harness_commit": setups[0]["harness_commit"],
            "recorded_at": datetime.now(UTC).isoformat(),
            "purpose": "Regression detection on GitHub-hosted runners only. Not a published comparison result.",
            **campaign_medians(recorded), "by_cpu_model": cpu_medians(recorded), "campaigns": recorded}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--campaign", action="append", required=True, type=campaign_argument,
                        metavar="RUN_ID=DIRECTORY", help="Artifact of one workflow run. Name every completed run of the series.")
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        baseline = record_baseline(args.campaign, args.release_tag)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    args.output.write_text(json.dumps(baseline, indent=2) + "\n")
    print(f"Recorded the median of {len(args.campaign)} campaigns in {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
