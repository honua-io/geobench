"""Verify and archive a paired HTTP trial of the mapped-source key window."""

import argparse
import fcntl
import gzip
import json
import math
import statistics
import subprocess
import sys
from collections import Counter
from pathlib import Path

from experiment import DATA_SHA256, read, runner

FOLLOWUP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FOLLOWUP / "metadata"))
from bbox_window import difference

ARMS = {"control": "honua", "candidate": "candidate"}
SHAPES = ("bbox-small", "bbox-medium", "bbox-empty", "mixed")
CLIENTS = 10
EXPECTED_COUNTS = {"bbox-small": 35, "bbox-medium": 7603, "bbox-empty": 0}
SQL_GROUPS = ("source_key_window", "source_page", "source_full_count", "source_bounded_count")


def dump_gzip(path, value):
    path.write_bytes(gzip.compress(json.dumps(value, separators=(",", ":")).encode(), mtime=0))


def load_gzip(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def read_fixtures(state):
    fixtures = {}
    oracles = []
    for arm, name in ARMS.items():
        path = state / name
        oracles.append(read(path / "oracle.json"))
        fixtures[arm] = {key: read(path / (key + ".json")) for key in
                         ("image", "database", "binding", "db-options", "key-window", "runtime")}
        fixtures[arm]["dataset_sha256"] = read(path / "fixture.json")["dataset_sha256"]
        # Retain Docker/kernel/CPU version and capacity without machine identity.
        engine = fixtures[arm]["runtime"]["docker_engine"]
        fixtures[arm]["runtime"]["docker_engine"] = {k: v for k, v in engine.items() if k not in ("Name", "ID")}
    if oracles[0] != oracles[1]:
        raise ValueError("Source oracles differ between arms")
    validate_fixtures(fixtures, oracles[0])
    return fixtures, oracles[0]


def validate_fixtures(fixtures, oracle):
    for key in ("image", "database", "binding", "db-options", "dataset_sha256"):
        if fixtures["control"][key] != fixtures["candidate"][key]:
            raise ValueError(f"{key} differs between arms")
    if fixtures["control"]["dataset_sha256"] != DATA_SHA256:
        raise ValueError("Unknown dataset")
    control = fixtures["control"]["runtime"]
    candidate = fixtures["candidate"]["runtime"]
    if control.keys() != candidate.keys() or control["docker_engine"] != candidate["docker_engine"]:
        raise ValueError("Runtime environments differ")
    for role in ("honua", "postgis-honua", "k6"):
        def settings(data):
            return {k: sorted(v) if k == "environment" else v for k, v in data.items() if k != "container"}
        if control[role]["container"] == candidate[role]["container"] or settings(control[role]) != settings(candidate[role]):
            raise ValueError(f"Expected independent containers with identical runtime settings for {role}")
    if {arm: fixtures[arm]["key-window"]["enabled"] for arm in ARMS} != {"control": False, "candidate": True}:
        raise ValueError("Expected candidate-only diagnostic switch")
    counts = {r["id"]: r["expected"]["matched"] for r in oracle["requests"]}
    if any(counts[k] != n for k, n in EXPECTED_COUNTS.items()) or oracle["limit"] != 100:
        raise ValueError("Unexpected source viewport counts")
    if Counter(oracle["mixed"]) != {"bbox-medium": 4, "equality": 3, "range": 2, "prefix": 1}:
        raise ValueError("Unexpected source mix")


def validate_block(http, sql, oracle, arm, shape, round_id, per_client):
    if (http["mode"], http["shape"], http["round"], http["clients"], http["perClient"]) != (
            arm, shape, round_id, CLIENTS, per_client):
        raise ValueError("Block identity or work size mismatch")
    samples = http["samples"]
    indices = Counter((s["client"], s["seq"]) for s in samples)
    if indices != Counter((client, seq) for client in range(CLIENTS) for seq in range(per_client)):
        raise ValueError("Incomplete or duplicated HTTP samples")
    names = oracle["mixed"] if shape == "mixed" else [shape]
    cases = {r["id"]: r for r in oracle["requests"]}
    calls = Counter()
    for s in samples:
        name = names[(s["client"] + s["seq"]) % len(names)]
        if (s["requestId"] != name or s.get("error") or s["status"] != 200 or s["bytes"] <= 0
                or not math.isfinite(s["duration"]) or s["duration"] <= 0):
            raise ValueError(f"Unverified {arm} {shape} HTTP sample {s.get('id')}")
        if arm == "candidate" and name in EXPECTED_COUNTS:
            calls["source_key_window"] += 1
        else:
            calls["source_page"] += 1
            if len(cases[name]["expected"]["features"]) == oracle["limit"]:
                calls["source_full_count"] += 1
    actual = {k: sql.get(k, {}).get("calls", 0) for k in SQL_GROUPS}
    if any(actual[k] != calls[k] for k in SQL_GROUPS):
        raise ValueError(f"{arm} {shape} round {round_id}: SQL calls {actual}, expected {dict(calls)}")
    if not math.isfinite(http["elapsed"]) or http["elapsed"] <= 0:
        raise ValueError("Invalid block duration")
    source_exec_ms = sum(sql.get(k, {}).get("total_exec_time", 0) for k in SQL_GROUPS)
    return {"verified": len(samples), "rps": 1000 * len(samples) / http["elapsed"],
            "p95_ms": sorted(s["duration"] for s in samples)[math.ceil(.95 * len(samples)) - 1],
            "source_exec_ms_per_request": source_exec_ms / len(samples), "source_calls": actual}


def summarize(directory):
    oracle = load_gzip(directory / "oracle.json.gz")
    manifest = read(directory / "manifest.json")
    validate_fixtures(manifest["fixtures"], oracle)
    blocks = load_gzip(directory / "blocks.json.gz")
    expected = {(arm, shape, r) for r in range(manifest["rounds"] + 1) for shape in SHAPES for arm in ARMS}
    rows = {}
    for block in blocks:
        http = block["http"]
        key = arm, shape, r = http["mode"], http["shape"], http["round"]
        if key not in expected or key in rows:
            raise ValueError(f"Unexpected or duplicate block {key}")
        if block["before"]["container"] != manifest["fixtures"][arm]["runtime"]["postgis-honua"]["container"]:
            raise ValueError("Statement snapshot belongs to another database")
        sql = difference(block["before"], block["after"])
        rows[key] = validate_block(http, sql, oracle, arm, shape, r,
                                   manifest["per_client"] if r else manifest["warm_per_client"])
    if set(rows) != expected:
        raise ValueError("Missing paired HTTP or SQL blocks")
    results = {}
    for shape in SHAPES:
        pairs = [{arm: rows[arm, shape, r] for arm in ARMS} for r in range(1, manifest["rounds"] + 1)]
        for pair in pairs:
            pair["rps_ratio"] = pair["candidate"]["rps"] / pair["control"]["rps"]
            pair["p95_ratio"] = pair["candidate"]["p95_ms"] / pair["control"]["p95_ms"]
        medians = {arm: {k: statistics.median(p[arm][k] for p in pairs)
                         for k in ("rps", "p95_ms", "source_exec_ms_per_request")} for arm in ARMS}
        results[shape] = {"medians": medians, "pairs": pairs,
                          "median_paired_rps_ratio": statistics.median(p["rps_ratio"] for p in pairs),
                          "median_paired_p95_ratio": statistics.median(p["p95_ratio"] for p in pairs),
                          "target_pairs": sum(p["rps_ratio"] >= 1.25 and p["p95_ratio"] <= 1 for p in pairs)}
    return {"all_verified": sum(v["verified"] for v in rows.values()),
            "timed_verified": sum(v["verified"] for key, v in rows.items() if key[-1]), "shapes": results}


def run(state, rounds, per_client):
    if min(rounds, per_client) < 1:
        raise ValueError("Positive rounds and work size required")
    destination = state / "shareable"
    destination.mkdir()
    fixtures, oracle = read_fixtures(state)
    dump_gzip(destination / "oracle.json.gz", oracle)
    manifest = {"rounds": rounds, "clients": CLIENTS, "per_client": per_client, "warm_per_client": 5,
                "fixtures": fixtures, "order": "control first on odd rounds, candidate first on even; shape order reverses on even"}
    runner.write(destination / "manifest.json", manifest)
    origins = {arm: read(state / name / "handoff.json")["base"] for arm, name in ARMS.items()}
    output = state / "blocks"
    with open(runner.HOST_MEASUREMENT_LOCK, "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        subprocess.run(["node", str(FOLLOWUP / "ogc-bbox-stages/replay.mjs"), origins["candidate"],
                        str(state / "honua/oracle.json"), str(output), "key-window", str(rounds), str(per_client),
                        origins["control"], str(state)], check=True)
    blocks = []
    for path in sorted(output.glob("*.json.gz")):
        prefix = path.name.removesuffix(".json.gz")
        blocks.append({"http": load_gzip(path), **{k: read(output / f"{prefix}-{k}.json") for k in ("before", "after")}})
    dump_gzip(destination / "blocks.json.gz", blocks)
    summary = summarize(destination)
    runner.write(destination / "summary.json", summary)
    print(f"{summary['timed_verified']} measured and {summary['all_verified']} total requests verified", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    replay = actions.add_parser("run")
    replay.add_argument("state", type=Path)
    replay.add_argument("--rounds", type=int, default=5)
    replay.add_argument("--per-client", type=int, default=20)
    check = actions.add_parser("summarize")
    check.add_argument("evidence", type=Path)
    args = parser.parse_args()
    if args.action == "run":
        run(args.state.resolve(), args.rounds, args.per_client)
    else:
        print(json.dumps(summarize(args.evidence), indent=2))
