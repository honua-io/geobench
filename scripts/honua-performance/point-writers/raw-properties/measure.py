"""Pair the production OGC raw collection writers on deterministic attribute shapes."""
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from statistics import median

ARMS = ("baseline", "candidate")
ROUNDS = 24
PAGES = {"stable": 20, "mixed": 20, "three": 200, "two": 200, "single": 200, "empty": 200}
TIMESTAMP = rb',"timeStamp":"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}Z"}'


def compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def fixtures():
    data, expected = {}, {}
    for shape, count in (("stable", 100), ("mixed", 100), ("three", 3), ("two", 2), ("single", 1), ("empty", 0)):
        rows, features = [], []
        fields = ["feature_name", "category", "status", "priority", "temperature", "population",
                  "created_at", "updated_at", "country_code", "description"]
        for i in range(1, count + 1):
            values = [f"feature_{i}", "park", "active", i % 4, 12.5, i * 123,
                      "2026-01-01", "2026-01-03", "US", f"Benchmark point {i}"]
            attributes = dict(zip(fields, values, strict=True))
            # jsonb presents these ASCII keys by byte length and then by their bytes.
            keys = sorted(fields, key=lambda f: (len(f), f))
            if shape == "mixed" and i % 2:
                keys.reverse()
                keys.remove("temperature")
                attributes.pop("temperature")
            pairs = [(k, attributes[k]) for k in keys]
            if shape == "mixed" and i % 3 == 0:
                pairs = [(k.upper() if k == "category" else k, v) for k, v in pairs]
                pairs.extend([("category", "ignore the second occurrence"), ("extra", i)])
            raw = "{" + ",".join(f"{compact(k)}:{compact(v)}" for k, v in pairs) + "}"
            geom = {"type": "Point", "coordinates": [i, -i]}
            rows.append({"id": i, "attributes": raw, "geometry": geom})
            features.append({"type": "Feature", "id": i, "geometry": geom, "properties": attributes})
        data[shape] = {"fields": fields, "rows": rows}
        collection = {"type": "FeatureCollection", "features": features, "numberMatched": 100_000,
                      "numberReturned": count, "links": []}
        for writer in ("point", "geojson"):
            expected[f"{writer}-{shape}"] = compact(collection).encode()[:-1]
    return data, expected


def exchange(worker, case, count):
    worker.stdin.write(f"{case} {count}\n")
    worker.stdin.flush()
    line = worker.stdout.readline()
    if not line:
        raise RuntimeError(f"writer worker stopped while measuring {case}")
    elapsed, allocated = map(float, line.split())
    return elapsed, allocated


def run(scratch, output):
    data, expected = fixtures()
    fixture = scratch / "fixture.json"
    fixture.write_text(compact(data))
    report = {"rounds": ROUNDS, "pages_per_sample": PAGES, "tiered_compilation": False,
              "processor_count": 1, "cpu_affinity": sorted(os.sched_getaffinity(0)), "runtime": {}, "cases": {}}
    cases = list(expected)
    samples = []
    with ExitStack() as stack:
        workers = {}
        for arm in ARMS:
            folder = scratch / arm
            worker = stack.enter_context(subprocess.Popen(
                ["dotnet", folder / "Honua.Server.Tests.dll", fixture, folder],
                text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
            stack.callback(worker.stdin.close)
            ready = worker.stdout.readline().strip().split("\t")
            if len(ready) != 2:
                raise RuntimeError(f"{arm} worker failed to start")
            assembly = folder / "Honua.Protocols.OgcApi.dll"
            report["runtime"][arm] = {"framework": ready[0], "server_gc": ready[1] == "True",
                                      "assembly_sha256": hashlib.sha256(assembly.read_bytes()).hexdigest()}
            workers[arm] = worker
            for case, prefix in expected.items():
                body = (folder / f"{case}.json").read_bytes()
                boundary = int((folder / f"{case}.prefix").read_text())
                if body[:boundary] != prefix or not re.fullmatch(TIMESTAMP, body[boundary:]):
                    raise ValueError(f"{arm} {case} differs from the expected bytes or stable ETag boundary")
                report["cases"][case] = {"stable_bytes": boundary, "stable_sha256": hashlib.sha256(prefix).hexdigest()}

        for case in cases:
            for worker in workers.values():
                exchange(worker, case, 100)
        for round_index in range(ROUNDS):
            start = round_index % len(cases)
            for case in cases[start:] + cases[:start]:
                for order, arm in enumerate(ARMS if round_index % 2 == 0 else ARMS[::-1], 1):
                    elapsed, allocated = exchange(workers[arm], case, PAGES[case.split("-")[1]])
                    samples.append({"round": round_index + 1, "case": case, "arm": arm, "order": order,
                                    "ms_per_page": elapsed, "bytes_per_page": allocated})
    for case in cases:
        for metric in ("ms_per_page", "bytes_per_page"):
            baseline, candidate = ([s[metric] for s in samples if s["case"] == case and s["arm"] == arm]
                                   for arm in ARMS)
            pairs = list(zip(baseline, candidate, strict=True))
            report["cases"][case][metric] = {
                "baseline_median": median(baseline), "candidate_median": median(candidate),
                "paired_reduction_pct": median(100 * (b - c) / b for b, c in pairs),
                "candidate_lower_pairs": sum(c < b for b, c in pairs)}
    with (output / "samples.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=samples[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(samples)
    (output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]))
