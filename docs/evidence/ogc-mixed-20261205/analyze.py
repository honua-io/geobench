"""Reproduce measured HTTP tails and corresponding CPU snapshots for the OGC diagnostic."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
MIXED = "mixed:vus:10"
SHAPES = ("bbox-medium", "equality", "range", "prefix")
POINTS = "mixed-http.csv.gz"
RECEIPT = "receipt.json"


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def checked_artifact(results, attempt, filename):
    path = f"{attempt['id']}/{filename}"
    data = (results / path).read_bytes()
    if hashlib.sha256(data).hexdigest() != attempt["artifact_sha256"][path]:
        raise ValueError(f"{path}: original artifact digest mismatch")
    return data


def http_points(raw):
    for line in raw.splitlines():
        if b'"feature_http_req_duration"' not in line:
            continue
        entry = json.loads(line)
        if entry["type"] != "Point" or entry["metric"] != "feature_http_req_duration":
            continue
        data = entry["data"]
        tags = data["tags"]
        if tags["phase"] == "measurement" and tags["valid"] == "true":
            yield data


def interior_snapshots(telemetry, scenario, points, server):
    times = [datetime.fromisoformat(p["time"]).timestamp() for p in points]
    low, high = min(times) + 2, max(times) - 2
    selected = []
    for row in telemetry:
        if (
            row["activity"] != f"{scenario}:measurement-and-drain"
            or not low <= row["time"] <= high
        ):
            continue
        suffix = f"-{server}-1"
        containers = {
            c["Name"]: float(c["CPUPerc"].rstrip("%")) for c in row["containers"]
        }
        (db_cpu,) = [
            v for k, v in containers.items() if k.endswith("-postgis" + suffix)
        ]
        (api_cpu,) = [
            v
            for k, v in containers.items()
            if k.endswith(suffix) and "-postgis-" not in k
        ]
        selected.append([db_cpu, api_cpu, row["database"]["source_active"]])
    if not selected:
        raise ValueError(f"No interior telemetry for {server} {scenario}")
    return selected


def extract(results, output):
    manifest = json.loads((results / "campaign.json").read_text())
    attempts = json.loads((results / "attempts.json").read_text())
    expected = {
        (r, s)
        for r in range(1, manifest["repetitions"] + 1)
        for s in manifest["servers"]
    }
    if len(attempts) != len(expected) or expected != {
        (a["repetition"], a["server"]) for a in attempts if a["status"] == "passed"
    }:
        raise ValueError("Expected a passed attempt for each scheduled arm")
    receipt = {}
    projected = io.StringIO()
    writer = csv.writer(projected, lineterminator="\n")
    writer.writerow(("attempt", "request", "http_ms"))
    for attempt in sorted(attempts, key=lambda a: (a["repetition"], a["server"])):
        name, rows = attempt["id"], attempt["rows"]
        telemetry = [
            json.loads(line)
            for line in checked_artifact(
                results, attempt, "telemetry.jsonl"
            ).splitlines()
        ]
        snapshots = {}
        for scenario in ("bbox-small", MIXED):
            points = list(
                http_points(
                    checked_artifact(results, attempt, scenario + "-measurement.jsonl")
                )
            )
            snapshots[scenario] = interior_snapshots(
                telemetry, scenario, points, attempt["server"]
            )
            if scenario == MIXED:
                for point in points:
                    writer.writerow((name, point["tags"]["request"], point["value"]))
        receipt[name] = {
            "sha256": {
                filename: attempt["artifact_sha256"][f"{name}/{filename}"]
                for filename in (
                    MIXED + "-measurement.jsonl",
                    "bbox-small-measurement.jsonl",
                    "telemetry.jsonl",
                    "source-query.log",
                    "oracle.json",
                )
            },
            "mixed_counts": rows[MIXED]["requests"],
            "mixed_http_ms": rows[MIXED]["http_req_duration_ms"],
            "mixed_throughput": rows[MIXED]["throughput"],
            "mixed_valid_completions": rows[MIXED]["counts"]["measurement"],
            "measurement_seconds": manifest["measurement"],
            "standalone_p95_ms": {
                s: rows[s]["http_req_duration_ms"]["p95"]
                for s in ("bbox-small", "equality")
            },
            "snapshots_db_cpu_pct_api_cpu_pct_source_active": snapshots,
        }
    output.mkdir(parents=True, exist_ok=True)
    with (
        (output / POINTS).open("wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as stream,
    ):
        stream.write(projected.getvalue().encode())
    (output / RECEIPT).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


def report(directory):
    receipt = json.loads((directory / RECEIPT).read_text())
    samples = defaultdict(lambda: defaultdict(list))
    with gzip.open(directory / POINTS, "rt", newline="") as stream:
        for point in csv.DictReader(stream):
            value = float(point["http_ms"])
            if not math.isfinite(value) or value < 0:
                raise ValueError("Invalid HTTP duration")
            samples[point["attempt"]][point["request"]].append(value)
    if samples.keys() != receipt.keys():
        raise ValueError("Missing or unexpected attempts")
    print(
        "| Attempt | Standalone small bbox | Standalone equality | All mixed | "
        "Medium bbox | Equality | Range | Prefix | Medium bbox / mixed tail |"
    )
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for name, r in sorted(receipt.items()):
        groups = samples[name]
        counts = {s: len(v) for s, v in groups.items()}
        if groups.keys() != set(SHAPES) or counts != r["mixed_counts"]:
            raise ValueError(f"{name}: mixed counts differ from the campaign")
        all_values = [v for group in groups.values() for v in group]
        if len(all_values) != r["mixed_valid_completions"] or (
            len(all_values) / r["measurement_seconds"] != r["mixed_throughput"]
        ):
            raise ValueError(
                f"{name}: mixed count or throughput differs from the campaign"
            )
        distribution = {
            f"p{percent}": percentile(all_values, percent / 100)
            for percent in (50, 95, 99)
        }
        if distribution != r["mixed_http_ms"]:
            raise ValueError(
                f"{name}: mixed HTTP distribution differs from the campaign"
            )
        cutoff = distribution["p95"]
        tail = (
            sum(v >= cutoff for v in groups["bbox-medium"]),
            sum(v >= cutoff for v in all_values),
        )
        standalone = r["standalone_p95_ms"]
        quantiles = [
            standalone["bbox-small"],
            standalone["equality"],
            cutoff,
            *(percentile(groups[s], 0.95) for s in SHAPES),
        ]
        cells = [name, *(f"{x:.2f}" for x in quantiles), f"{tail[0]}/{tail[1]}"]
        print("| " + " | ".join(cells) + " |")

    print(
        "\n| Attempt | Samples, small / mixed | DB CPU %, small / mixed | "
        "API CPU %, small / mixed | Active source sessions, small / mixed |"
    )
    print("|---|---:|---:|---:|---:|")
    for name, r in sorted(receipt.items()):
        snapshots = r["snapshots_db_cpu_pct_api_cpu_pct_source_active"]
        small, mixed = snapshots["bbox-small"], snapshots[MIXED]
        small_med = [statistics.median(values) for values in zip(*small)]
        mixed_med = [statistics.median(values) for values in zip(*mixed)]
        cells = [
            name,
            f"{len(small)} / {len(mixed)}",
            *(f"{a:.1f} / {b:.1f}" for a, b in zip(small_med, mixed_med)),
        ]
        print("| " + " | ".join(cells) + " |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--extract", type=Path, help="original campaign result directory"
    )
    parser.add_argument(
        "--directory",
        type=Path,
        default=HERE,
        help="directory for the compressed projection and receipt",
    )
    args = parser.parse_args()
    if args.extract:
        extract(args.extract, args.directory)
    report(args.directory)
