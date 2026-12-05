"""Pair two managed point writers on three full GeoBench OGC point pages."""
import csv
import hashlib
import importlib.util
import itertools
import json
import os
import platform
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
CAMPAIGN = HERE.parents[1] / "honua-verified-20261204"
ARMS = ("baseline", "candidate")
FILTERS = ("equality", "range", "prefix")
ROUNDS = 24
PAGES = 20
WARMUP = 150
SEED_SHA = "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276"
BASE_URL = "http://localhost:57638/ogc/features/collections/1/items"
ASSEMBLIES = ("Honua.Core.dll", "Honua.Geometry.dll", "Honua.Protocols.OgcApi.dll", "Honua.Server.dll")


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def make_fixture(seed, oracle):
    if file_sha(seed) != SEED_SHA:
        raise ValueError("Generate the canonical seed using data/small/generate.py")
    rows = oracle.fixture(seed, False)
    cases = {n: oracle.make_query(BASE_URL, rows, box, attr, off)
             for n, box, attr, off in oracle.cases() if n in FILTERS}
    ids = {i for _, matches, _ in cases.values() for i, _ in matches[:100]}
    selected = {}
    with seed.open() as stream:
        for i, line in enumerate((x for x in stream if x.startswith("feature_")), 1):
            if i not in ids:
                continue
            name, category, status, priority, temp, pop, created, updated, country, desc, point = line.rstrip().split("\t")
            x, y = map(float, point.split("(")[1][:-1].split())
            temp = float(temp)
            selected[i] = {"x": x, "y": y, "attributes": {
                "id": i, "feature_name": name, "category": category, "status": status,
                "priority": int(priority), "temperature": int(temp) if temp.is_integer() else temp,
                "population": int(pop), "created_at": datetime.fromisoformat(created).isoformat(),
                "updated_at": datetime.fromisoformat(updated).isoformat(), "country_code": country,
                "description": desc}}
    return ({n: {"url": url, "rows": [selected[i] for i, _ in matches[:100]]}
             for n, (url, matches, _) in cases.items()}, cases)


def exchange(worker, predicate, count):
    worker.stdin.write(f"{predicate} {count}\n")
    worker.stdin.flush()
    return tuple(map(float, worker.stdout.readline().strip().split("\t")))


def main():
    scratch, dotnet, output = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    spec = importlib.util.spec_from_file_location("page_oracle", CAMPAIGN / "verify-pages.py")
    oracle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oracle)
    fixture, queries = make_fixture(HERE.parents[3] / "data/small/init.sql", oracle)
    (scratch / "input.json").write_text(json.dumps(fixture))
    gold = json.loads((CAMPAIGN / "page-fingerprints.json").read_text())["seed-omit"]
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    report = {"rounds": ROUNDS, "pages_per_sample": PAGES, "warmup_pages_per_filter_per_arm": WARMUP,
              "seed_sha256": SEED_SHA, "processor_affinity": cpu, "platform": platform.platform(),
              "sdk_version": subprocess.check_output([dotnet, "--version"], cwd=scratch, text=True).strip(),
              "assembly_sha256": {}, "runtime": {}, "filters": {}}
    samples = []
    with ExitStack() as stack:
        workers = {}
        for arm in ARMS:
            app = scratch / arm
            report["assembly_sha256"][arm] = {f: file_sha(app / f) for f in ASSEMBLIES}
            command = [dotnet, "exec", "--runtimeconfig", app / "Honua.Server.runtimeconfig.json",
                       "--depsfile", app / "Honua.Server.deps.json", app / "Honua.Server.Tests.dll",
                       arm, scratch / "input.json", output]
            worker = stack.enter_context(subprocess.Popen(command, text=True, stdin=subprocess.PIPE,
                                                          stdout=subprocess.PIPE))
            stack.callback(worker.stdin.close)
            ready = worker.stdout.readline().strip().split("\t")
            if len(ready) != 3 or ready[0] != "ready":
                raise RuntimeError(f"{arm} failed to start")
            report["runtime"][arm] = {"framework": ready[1], "server_gc": ready[2] == "True"}
            workers[arm] = worker

        for name in FILTERS:
            _, matches, offset = queries[name]
            ids = [i for i, _ in matches[:100]]
            expectation = gold[name]
            for arm in ARMS:
                doc = json.loads((output / f"{arm}-{name}.json").read_text())
                fingerprint, _ = oracle.verify_page(doc, matches, offset, False)
                if (len(matches), fingerprint) != (expectation["matches"], expectation["sha256"]):
                    raise ValueError(f"{arm} {name} differs from HTTP oracle: {fingerprint}, expected {expectation}")
            report["filters"][name] = {"matches": len(matches), "first_id": ids[0], "last_id": ids[-1],
                                       "page_sha256": expectation["sha256"]}
        for name, arm in itertools.product(FILTERS, ARMS):
            exchange(workers[arm], name, WARMUP)
        for r in range(ROUNDS):
            for name in FILTERS[r % 3:] + FILTERS[:r % 3]:
                for order, arm in enumerate(ARMS if r % 2 == 0 else ARMS[::-1], 1):
                    ms, alloc = exchange(workers[arm], name, PAGES)
                    samples.append({"round": r + 1, "predicate": name, "order": order, "arm": arm,
                                    "ms_per_page": ms, "bytes_per_page": alloc})
    with (output / "samples.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=samples[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(samples)
    for name in FILTERS:
        for metric in ("ms_per_page", "bytes_per_page"):
            base, cand = ([s[metric] for s in samples if s["predicate"] == name and s["arm"] == a] for a in ARMS)
            report["filters"][name][metric] = {
                "baseline_median": median(base), "candidate_median": median(cand),
                "median_paired_reduction_pct": median(100 * (b - c) / b for b, c in zip(base, cand)),
                "candidate_lower_pairs": sum(c < b for b, c in zip(base, cand))}
    (output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
