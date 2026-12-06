"""Recompute the archived direct comparison from the recorded HTTP attempts."""

import csv
import gzip
import json
import math
import statistics
from collections import Counter, defaultdict
from itertools import groupby
from pathlib import Path

ROOT = Path(__file__).resolve().parent
METRICS = ("p95_ms", "headers_p95_ms", "body_transfer_p95_ms", "passed_s")


def p95(values):
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


def verify_block(block, rows, proof):
    measured = [row for row in rows if row["phase"] == "measure"]
    warm = [row for row in rows if row["phase"] == "warm"]
    assert len(rows) == len(measured) + len(warm)
    assert len(measured) == block["attempted"] == block["passed"] == 24
    assert len(warm) == block["warm_attempted"] == block["warm_passed"] == block["clients"] * 2
    assert sorted(int(row["request"]) for row in measured) == list(range(1, 25))
    assert len({row["worker"] for row in measured}) == block["clients"]
    assert all(row["error"] == "" and row["status"] == "200" for row in rows)
    assert all(row["sha256"] == proof["sha256"] and int(row["bytes"]) == proof["bytes"] for row in rows)

    starts = [int(row["start_ns"]) for row in measured]
    ends = [int(row["end_ns"]) for row in measured]
    totals = [int(row["total_ns"]) for row in measured]
    headers = [int(row["headers_ns"]) for row in measured]
    transfers = [total - header for total, header in zip(totals, headers, strict=True)]
    assert all(end - start == total >= header > 0 for start, end, total, header in
               zip(starts, ends, totals, headers, strict=True))
    wall = (max(ends) - min(starts)) / 1e9
    assert block["wall_s"] == wall and block["passed_s"] == len(measured) / wall
    assert block["passed_bytes"] == sum(int(row["bytes"]) for row in measured)
    for metric, values in zip(METRICS[:3], [totals, headers, transfers], strict=True):
        assert block[metric] == p95(value / 1e6 for value in values)

    database = block["database"]
    for stage, values in database["stages"].items():
        counters = block["pg_deltas"][stage].values()
        assert values["calls"] == sum(row["calls"] for row in counters) == len(measured)
        assert values["exec_ms_per_attempt"] == sum(row["total_exec_time"] for row in counters) / len(measured)
    table = block["pg_deltas"]["tables"]["raster_data"]
    for key, counter in [("hits", "hit"), ("reads", "read")]:
        assert database[f"parent_toast_{key}_per_attempt"] == table.get(f"toast_blks_{counter}", 0) / len(measured)


def verify():
    summary = json.loads((ROOT / "summary.json").read_text())
    proofs = json.loads((ROOT / "oracles.json").read_text())
    with gzip.open(ROOT / "blocks.json.gz", "rt") as stream:
        blocks = json.load(stream)
    attempts = defaultdict(list)
    with gzip.open(ROOT / "attempts.csv.gz", "rt") as stream:
        for row in csv.DictReader(stream):
            key = int(row["repeat"]), int(row["clients"]), row["product"], row["arm"]
            attempts[key].append(row)
    assert len(attempts) == len(blocks) == 84
    assert len(proofs) == 7 and len(summary["cells"]) == 14
    assert not summary["resource_errors"] and summary["resources_before"] == summary["resources_after"]
    for product in proofs.values():
        assert product["verdict"] == "Comparable"
        for arm in product["arms"].values():
            assert arm["source_window_status"] == "verified"
            assert arm["source_sha256"] == summary["source_sha256"]
            band = arm["decoded_pixels"]["bands"][0]
            assert all(band[key] == arm["source"]["band"][key] for key in ("dtype", "sample_sha256", "mask_sha256"))
    for block in blocks:
        key = tuple(block[k] for k in ("repeat", "clients", "product", "arm"))
        verify_block(block, attempts.pop(key), proofs[block["product"]]["arms"][block["arm"]])
    assert not attempts
    assert Counter(block["arm"] for block in blocks[::2]) == {"baseline": 21, "candidate": 21}
    for left, right in zip(blocks[::2], blocks[1::2], strict=True):
        assert all(left[k] == right[k] for k in ("repeat", "clients", "product"))
        assert left["arm"] != right["arm"]
    for cell in summary["cells"]:
        assert cell["qualified"] and cell["database_counts_qualified"]
        matching = [b for b in blocks if b["product"] == cell["product"] and b["clients"] == cell["clients"]]
        pairs = [list(pair) for _, pair in groupby(matching, key=lambda block: block["repeat"])]
        assert len(pairs) == 3 and all(len(pair) == 2 for pair in pairs)
        assert pairs[0][0]["arm"] == pairs[2][0]["arm"] != pairs[1][0]["arm"]
        for metric in METRICS:
            for arm, details in cell["arms"].items():
                values = [b[metric] for b in matching if b["arm"] == arm]
                assert details[metric] == {"min": min(values), "median": statistics.median(values), "max": max(values)}
            name = f"paired_candidate_over_baseline_{metric}"
            if name in cell:
                ratios = []
                for pair in pairs:
                    values = {block["arm"]: block[metric] for block in pair}
                    ratios.append(values["candidate"] / values["baseline"])
                assert cell[name] == ratios
    print("Verified 14 cells, 84 blocks, 2,016 measured requests and 420 warmups.")


if __name__ == "__main__":
    verify()
