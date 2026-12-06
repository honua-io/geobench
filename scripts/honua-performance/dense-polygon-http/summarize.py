"""Produce a portable summary from one completed AB/BA polygon HTTP replay."""

import json
import statistics
import sys
from pathlib import Path

ARMS = ("serial", "grouped")


def summarize(out):
    rows = [json.loads(line) for line in (out / "waves.jsonl").read_text().splitlines()]
    settings = json.loads((out / "database.json").read_text())
    block_bytes = int(settings["block_size"])
    blocks = range(1, 7)
    expected = [
        (block, arm) for block in blocks for arm in (ARMS if block % 2 else ARMS[::-1])
    ]
    if [(r["block"], r["arm"]) for r in rows] != expected or any(
        len(r["latency_ms"]) != 2 for r in rows
    ):
        raise ValueError(
            "Expected six complete paired blocks of two clients in alternating order"
        )

    metrics = {}
    by_arm = {arm: [row for row in rows if row["arm"] == arm] for arm in ARMS}
    for arm, waves in by_arm.items():
        for row in waves:
            if sum(row["latency_ms"]) <= row["wave_ms"]:
                raise ValueError(
                    f"Requests did not overlap in {arm} block {row['block']}"
                )
            if row["calls"] != (8 if arm == "serial" else 6):
                raise ValueError(
                    f"Unexpected SQL call count in {arm} block {row['block']}"
                )
        samples = [ms for row in waves for ms in row["latency_ms"]]
        count = len(samples)
        metrics[arm] = {
            "verified_http_200_responses": count,
            "http_errors": 0,
            "p50_ms": round(statistics.median(samples), 3),
            "p95_ms": round(
                statistics.quantiles(samples, n=100, method="inclusive")[94], 3
            ),
            "requests_per_second": round(
                1000 * count / sum(r["wave_ms"] for r in waves), 5
            ),
            "sql_calls_per_request": sum(r["calls"] for r in waves) / count,
            "sql_ms_per_request": round(
                sum(r["total_exec_time"] for r in waves) / count, 3
            ),
            "temp_read_mib_per_request": sum(r["temp_blks_read"] for r in waves)
            * block_bytes
            / (count * 2**20),
            "temp_written_mib_per_request": sum(r["temp_blks_written"] for r in waves)
            * block_bytes
            / (count * 2**20),
        }

    paired = [
        round(
            100
            * (
                1
                - statistics.median(c["latency_ms"])
                / statistics.median(b["latency_ms"])
            ),
            3,
        )
        for b, c in zip(by_arm["serial"], by_arm["grouped"], strict=True)
    ]
    return {
        "assembly_sha256": dict(
            reversed(line.split())
            for line in (out / "assembly-sha256.txt").read_text().splitlines()
        ),
        "database": settings,
        "runtime": (out / "runtime.txt").read_text().splitlines(),
        "warmup_responses": json.loads((out / "responses.json").read_text()),
        "metrics": metrics,
        "paired_median_latency_reduction_pct": paired,
        "median_paired_reduction_pct": round(statistics.median(paired), 3),
        "waves": rows,
    }


if __name__ == "__main__":
    print(json.dumps(summarize(Path(sys.argv[1])), indent=2))
