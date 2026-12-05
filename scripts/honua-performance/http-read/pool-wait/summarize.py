#!/usr/bin/env python3
"""Collect driver-pool counters and independent Honua admission samples."""

import argparse
import csv
import json
from pathlib import Path


def pools(path):
    with path.open() as stream:
        rows = [
            {key: float(value) if key == "wait_ms" else int(value) for key, value in row.items()}
            for row in csv.DictReader(stream)
        ]
    if not rows or any(
        row["end_pending"] or row["wait_starts"] != row["wait_ends"] or row["driver_limit"] < 0
        for row in rows
    ):
        raise ValueError(f"Missing or undrained driver pool counters in {path}")
    for row in rows:
        if row["driver_limit"] == 0:
            row["driver_limit"] = None  # This command tag did not publish a pool maximum.
    return rows


def summarize(directory):
    positive = pools(directory / "positive.csv")
    if not any(
        row["driver_limit"] == 1 and row["wait_starts"] == row["peak_pending"] == 1 and row["wait_ms"] >= 130
        for row in positive
    ):
        raise ValueError("The driver listener missed the deliberately contended checkout")
    windows = []
    for arm in ("a4", "b8", "b8r", "a4r"):
        for rate in (160, 320):
            label = f"{arm}-{rate}"
            metrics = json.loads((directory / f"{label}.json").read_text())["metrics"]
            counts = {
                key: int(metrics.get(key, {}).get("count", 0))
                for key in ("http_reqs", "valid_responses", "responses_503", "other_failures", "dropped_iterations")
            }
            if not counts["http_reqs"] or counts["http_reqs"] != sum(
                counts[key] for key in ("valid_responses", "responses_503", "other_failures")
            ):
                raise ValueError(f"Response counters disagree in {label}")
            driver = pools(directory / "markers" / f"end-{label}.csv")
            expected_pool_limit = 4 if arm.startswith("a") else 8
            if not any(row["commands"] > 0 and row["driver_limit"] == expected_pool_limit for row in driver):
                raise ValueError(f"No active driver pool reporting the configured limit in {label}")
            samples = [
                json.loads(line) for line in (directory / f"{label}-gate.ndjson").read_text().splitlines()
            ]
            gate = [sample["queryAdmission"] for sample in samples]
            if len(gate) < 2 or any(row["currentLimit"] != 4 or row["adaptiveEnabled"] for row in gate):
                raise ValueError(f"Expected sampled fixed admission four in {label}")
            windows.append({
                "arm": arm, "configured_pool_limit": expected_pool_limit,
                "scheduled_per_second": rate, "seconds": 12,
                **counts, "http_p95_ms": round(metrics["http_req_duration"]["p(95)"], 3),
                "driver_pools": driver,
                "gate": {
                    "samples": len(gate),
                    "provider_failures_delta": samples[-1]["totalFailures"] - samples[0]["totalFailures"],
                    "provider_timeouts_delta": samples[-1]["totalTimeouts"] - samples[0]["totalTimeouts"],
                    "max_sampled_in_flight": max(row["inFlight"] for row in gate),
                    "max_sampled_queued": max(row["queuedWaiters"] for row in gate),
                    "max_sampled_wait_ewma_ms": round(max(row["queueWaitEwmaMs"] for row in gate), 3),
                    "observations": [
                        [sample["timestamp"], row["inFlight"], row["queuedWaiters"], round(row["queueWaitEwmaMs"], 3)]
                        for sample, row in zip(samples, gate, strict=True)
                    ],
                },
            })
    return {"positive_control": positive, "windows": windows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New output directory populated by run.sh")
    print(json.dumps(summarize(parser.parse_args().directory), indent=2))
