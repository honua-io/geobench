#!/usr/bin/env python3
"""Validate all three HTTP arms and export k6, CPU and point-page tables."""

import argparse
import csv
import json
import math
import re
import runpy
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "scripts"))
from k6_results import validation_failures

ARMS = ("base", "planner", "candidate")
CLASSES = ("bbox", "equality", "range", "like")
ROUNDS = (1, 2, 3)


def normalize_run(raw, arm, repeat, track, *, isolated_level=None):
    run = f"{arm}{repeat}" + (f"-{track}" if track != "mixed" else "")
    levels, seconds, classes = ((1, 10, 50, 100), 20, CLASSES) if track == "mixed" else ((5,), 12, (track,))
    if isolated_level is not None:
        run = f"{arm}{repeat}-{isolated_level}"
        levels = (isolated_level,)
    summary = json.loads((raw / f"{run}.json").read_text())
    expected = [frozenset((("concurrency", str(level)), ("workload", name))) for level in levels for name in classes]
    failures = validation_failures(summary, expected)
    if failures:
        raise ValueError(f"{run}: {', '.join(failures)}")
    metrics = summary["metrics"]
    if metrics["checks"].get("passes", 0) <= 0:
        raise ValueError(f"{run}: missing successful response checks")
    samples = []
    measured = 0
    for level in levels:
        level_tags = f"{{concurrency:{level}}}"
        level_count = metrics["http_reqs" + level_tags]["count"]
        class_count = 0
        for name in ("all", *classes):
            tags = level_tags if name == "all" else f"{{concurrency:{level},workload:{name}}}"
            count = metrics["http_reqs" + tags]["count"]
            if name != "all":
                class_count += count
            if name != "all" and track != "mixed":
                continue  # The one selected class equals the full single-workload stage.
            latency = metrics["http_req_duration" + tags]
            samples.append({
                "arm": arm, "repeat": repeat, "track": track, "clients": level, "workload": name,
                "responses": count, "per_second": round(count / seconds, 2),
                "p50_ms": round(latency["med"], 3), "p95_ms": round(latency["p(95)"], 3),
                "p99_ms": round(latency["p(99)"], 3),
            })
        if level_count != class_count:
            raise ValueError(f"{run} at {level} VUs: class counts {class_count} differ from total {level_count}")
        measured += level_count
    total = metrics["http_reqs"]["count"]
    if total <= measured:
        raise ValueError(f"{run}: expected additional warmup traffic, measured {measured}, overall {total}")
    cpu = []
    for service in ("honua", "postgis-honua"):
        snapshots = []
        for moment in ("before", "after"):
            path = raw / f"{run}-{service}-{moment}"
            snapshots.append(dict(line.split() for line in path.read_text().splitlines()))
        before, after = snapshots
        usage = int(after["usage_usec"]) - int(before["usage_usec"])
        throttled = int(after["throttled_usec"]) - int(before["throttled_usec"])
        if usage <= 0 or throttled < 0:
            raise ValueError(f"{run}/{service}: invalid CPU counter changes {usage}, {throttled}")
        cpu.append({
            "arm": arm, "repeat": repeat, "track": track, "service": service, "responses_including_warmup": total,
            "cpu_seconds": round(usage / 1e6, 5), "cpu_ms_per_response": round(usage / total / 1e3, 5),
            "throttled_seconds": round(throttled / 1e6, 5),
        })
        if isolated_level is not None:
            cpu[-1]["clients"] = isolated_level
    return samples, cpu


def original_page_runs():
    expected = {f"{arm}{repeat}": "seed-omit" for arm in ARMS for repeat in ROUNDS}
    for arm in ("base", "candidate"):
        expected[f"{arm}-exact"] = "seed-exact"
        expected[f"clustered-{arm}"] = "clustered-omit"
        expected[f"clustered-{arm}-exact"] = "clustered-exact"
    expected["clustered-planner"] = "clustered-omit"
    for arm in ARMS:
        for repeat in (2, 3):
            expected[f"clustered-{arm}{repeat}"] = "clustered-omit"
    return expected


def normalize_pages(raw, expected):
    found = {path.name.removesuffix("-pages.json") for path in raw.glob("*-pages.json")}
    if found != expected.keys():
        raise ValueError(f"Page runs differ: missing={sorted(expected.keys() - found)}, extra={sorted(found - expected.keys())}")
    cases = {name for name, *_ in runpy.run_path(str(HERE / "verify-pages.py"))["cases"]()}
    records = []
    fingerprints = {}
    for path in sorted(raw.glob("*-pages.json")):
        run = path.name.removesuffix("-pages.json")
        policy = expected[run]
        data = json.loads(path.read_text())
        if data.keys() != cases:
            raise ValueError(f"{run}: expected the oracle's {len(cases)} cases")
        signature = {}
        for case, page in data.items():
            elapsed = page["elapsed_ms"]
            if (len(elapsed) != 5 or not all(math.isfinite(x) and x >= 0 for x in elapsed)
                    or page["median_ms"] != round(statistics.median(elapsed), 3)
                    or not isinstance(page["etag"], str) or not page["etag"]
                    or not isinstance(page["matches"], int) or page["matches"] < 0
                    or not re.fullmatch(r"[0-9a-f]{64}", page["sha256"])):
                raise ValueError(f"{run}/{case}: incomplete or invalid page samples")
            signature[case] = {field: page[field] for field in ("sha256", "matches", "etag")}
            records.append({
                "arm": run, "fixture_policy": policy, "case": case, "matches": page["matches"],
                "median_ms": page["median_ms"], "etag": page["etag"], "samples_ms": "/".join(map(str, elapsed)),
            })
        expected_signature = fingerprints.setdefault(policy, signature)
        for case in cases:
            if signature[case] != expected_signature[case]:
                raise ValueError(f"{run}/{case}: page differs across arms or rounds in {policy}")
    return records, fingerprints


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path, help="raw k6 exports, CPU snapshots, and page audits")
    parser.add_argument("output", type=Path, help="destination for k6.csv, cpu.csv, pages.csv and page-fingerprints.json")
    parser.add_argument("--viewport-policy", action="store_true", help="summarize the separate default/opt-in policy replay")
    args = parser.parse_args()
    samples, cpu = [], []
    if args.viewport_policy:
        arms = ("base", "auto", "forced")
        expected_pages = {f"{arm}{repeat}": "seed-omit" for arm in arms for repeat in ROUNDS}
        runs = [(arm, repeat, "mixed", level) for arm in arms for repeat in ROUNDS for level in (10, 100)]
        runs.extend((arm, repeat, "like", None) for arm in ("base", "auto") for repeat in ROUNDS)
    else:
        expected_pages = original_page_runs()
        runs = [(arm, repeat, track, None) for arm in ARMS for repeat in ROUNDS
                for track in (("mixed",) if arm == "planner" else ("mixed", "equality", "range", "like"))]
    for arm, repeat, track, level in runs:
        run_samples, run_cpu = normalize_run(args.raw, arm, repeat, track, isolated_level=level)
        if args.viewport_policy and track == "like":
            for row in run_cpu:
                row["clients"] = 5
        samples.extend(run_samples)
        cpu.extend(run_cpu)
    pages, fingerprints = normalize_pages(args.raw, expected_pages)
    args.output.mkdir(exist_ok=True, parents=True)
    write_csv(args.output / "k6.csv", samples)
    write_csv(args.output / "cpu.csv", cpu)
    write_csv(args.output / "pages.csv", pages)
    (args.output / "page-fingerprints.json").write_text(json.dumps(fingerprints, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
