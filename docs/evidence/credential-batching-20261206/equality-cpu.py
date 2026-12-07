"""Extract the prior OGC campaign's interior standalone equality CPU samples."""

import argparse
import csv
import json
import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def emit(campaign):
    previous = runpy.run_path(str(HERE.parent / "ogc-mixed-20261205" / "analyze.py"))
    attempts = json.loads((campaign / "attempts.json").read_text())
    expected = {(n, server) for n in range(1, 4) for server in ("honua", "geoserver")}
    if len(attempts) != len(expected) or expected != {
        (a["repetition"], a["server"]) for a in attempts if a["status"] == "passed"
    }:
        raise ValueError("Expected three passed attempts per server")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        [
            "attempt",
            "snapshot",
            "db_cpu_pct",
            "api_cpu_pct",
            "active_source_connections",
        ]
    )
    for attempt in sorted(attempts, key=lambda a: (a["repetition"], a["server"])):
        telemetry_data = previous["checked_artifact"](
            campaign, attempt, "telemetry.jsonl"
        )
        telemetry = [json.loads(line) for line in telemetry_data.splitlines()]
        http = previous["checked_artifact"](
            campaign, attempt, "equality-measurement.jsonl"
        )
        points = list(previous["http_points"](http))
        snapshots = previous["interior_snapshots"](
            telemetry, "equality", points, attempt["server"]
        )
        for i, snapshot in enumerate(snapshots, 1):
            writer.writerow([attempt["id"], i, *snapshot])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    emit(parser.parse_args().campaign)
