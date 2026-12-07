"""Summarize uniquely joined HTTP and application stopwatches from replay.mjs."""
import argparse
import gzip
import json
import math
import statistics
from pathlib import Path

BOUNDARIES = [
    ("pre_handler", "enter", "handler"),
    ("id_validation", "handler", "collection.begin"),
    ("collection_access", "collection.begin", "collection.end"),
    ("query_parse", "collection.end", "resolver.begin"),
    ("reader_resolution", "resolver.begin", "resolver.end"),
    ("source_dispatch", "resolver.end", "source.begin"),
    ("read_security", "source.begin", "security.end"),
    ("query_branch", "security.end", "connection.begin"),
    ("binding_resolution", "connection.begin", "connection.resolved"),
    ("provider_dispatch", "connection.resolved", "admission.begin"),
    ("admission", "admission.begin", "admission.end"),
    ("data_source_acquire", "admission.end", "pool.begin"),
    ("pool_open", "pool.begin", "pool.end"),
    ("lease", "pool.end", "connection.end"),
    ("page_setup", "connection.end", "page.begin"),
    ("page_execute_to_reader", "page.begin", "page.open"),
    ("page_read_materialize", "page.open", "page.rows"),
    ("page_finish", "page.rows", "page.end"),
    ("source_finish", "page.end", "source.end"),
    ("links", "source.end", "encode.begin"),
    ("geojson_encode", "encode.begin", "encode.end"),
    ("result", "encode.end", "handler.end"),
    ("execute_response", "handler.end", "exit"),
]
NESTED = [
    ("app", "enter", "exit"),
    ("source", "source.begin", "source.end"),
    ("connection", "connection.begin", "connection.end"),
    ("binding_decryption", "decrypt.begin", "decrypt.end"),
    ("page", "page.begin", "page.end"),
]


def credential_stages(mode):
    if mode == "parent":
        points = [("decrypt_before_provider", "decrypt.begin", "unwrap.begin"),
                  ("managed_unwrap", "unwrap.begin", "unwrap.end"),
                  ("decrypt_after_provider", "unwrap.end", "decrypt.end")]
    elif mode == "candidate":
        points = [("fingerprint_and_prep", "decrypt.begin", "batch.hash.end"),
                  ("lock_wait", "batch.hash.end", "batch.lock.acquired"),
                  ("enrollment", "batch.lock.acquired", "batch.enrolled"),
                  ("authorization_queue", "batch.enrolled", "batch.dispatch"),
                  ("dispatch_to_provider", "batch.dispatch", "unwrap.begin"),
                  ("managed_unwrap", "unwrap.begin", "unwrap.end"),
                  ("after_provider", "unwrap.end", "batch.ready"),
                  ("resume", "batch.ready", "decrypt.end")]
    else:
        return []
    return points


def distribution(values):
    ordered = sorted(values)
    return {
        "mean": round(statistics.mean(ordered), 5),
        "p50": round(statistics.median(ordered), 5),
        "p95": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 5),
    }


def summarize(block):
    samples = block["samples"]
    if len(samples) != block["clients"] * block["perClient"]:
        raise ValueError("incomplete client windows")
    if len({(row["client"], row["seq"]) for row in samples}) != len(samples):
        raise ValueError("duplicate client iteration")
    if any(row.get("error") or row["status"] != 200 for row in samples):
        raise ValueError("response oracle failed")
    elapsed = block["elapsed"]
    result = {
        "round": block["round"], "mode": block["mode"], "shape": block["shape"],
        "requests": len(samples), "http_ms": distribution([row["duration"] for row in samples]),
        "wall_ms": round(elapsed, 5), "rps": round(len(samples) * 1000 / elapsed, 5),
        "client_bytes": distribution([row["bytes"] for row in samples]),
    }
    if block["mode"] == "unmarked":
        return result
    stages = BOUNDARIES.copy()
    has_count = block["shape"] in {"bbox-medium", "equality"}
    if has_count:
        index = next(i for i, item in enumerate(stages) if item[0] == "source_finish")
        stages[index:index + 1] = [
            ("count_setup", "page.end", "count.begin"),
            ("count", "count.begin", "count.end"),
            ("source_finish", "count.end", "source.end"),
        ]
    credential = credential_stages(block["mode"])
    nested = NESTED + credential
    provider_calls = set()
    values = []
    frequency = block["frequency"]
    for row in samples:
        ticks = row["ticks"]
        if ("count.begin" in ticks) != has_count or ("count.end" in ticks) != has_count:
            raise ValueError("count path differs from the strict oracle")
        if credential:
            provider_calls.add((ticks["unwrap.begin"], ticks["unwrap.end"]))
        durations = {}
        for name, begin, end in stages + nested:
            if ticks[end] < ticks[begin]:
                raise ValueError(f"negative {name} in {row['id']}")
            durations[name] = (ticks[end] - ticks[begin]) * 1000 / frequency
        if credential and not math.isclose(sum(durations[name] for name, _, _ in credential),
                                           durations["binding_decryption"]):
            raise ValueError("credential intervals failed to partition decryption")
        exclusive_sum = sum(durations[name] for name, _, _ in stages)
        if not math.isclose(exclusive_sum, durations["app"]):
            raise ValueError("exclusive intervals failed to partition request")
        values.append(durations)
    if credential:
        if (block["mode"] == "parent" or block["clients"] == 1) and len(provider_calls) != len(samples):
            raise ValueError("unexpected sharing for parent or serial clients")
        result.update(clients=block["clients"], provider_calls=len(provider_calls),
                      start_utc=block["startUtc"], end_utc=block["endUtc"])
    slow = sorted(range(len(samples)), key=lambda i: samples[i]["duration"], reverse=True)[:math.ceil(len(samples) * 0.05)]
    server_span = (max(row["ticks"]["exit"] for row in samples) - min(row["ticks"]["enter"] for row in samples)) * 1000 / frequency
    # This is an elapsed-time difference, not a cross-clock timestamp comparison.
    # Egress can finish on the client before middleware has finished unwinding.
    residuals = [row["duration"] - value["app"] for row, value in zip(samples, values, strict=True)]
    result["http_minus_app_ms"] = {
        **distribution(residuals),
        "tail_mean": round(statistics.mean(residuals[i] for i in slow), 5),
    }
    for heading, specs in (("exclusive_ms", stages), ("inclusive_ms", nested)):
        result[heading] = {}
        for name, _, _ in specs:
            times = [row[name] for row in values]
            result[heading][name] = {
                **distribution(times),
                "tail_mean": round(statistics.mean(times[i] for i in slow), 5),
                "mean_concurrent": round(sum(times) / server_span, 5),
            }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    blocks = []
    for file in sorted(args.raw.glob("*.json.gz")):
        with gzip.open(file, "rt") as stream:
            block = json.load(stream)
        if block["round"] > 0:
            blocks.append(summarize(block))
    if not blocks:
        raise ValueError("no measured windows")
    args.output.write_text(json.dumps({"units": "ms unless specified", "blocks": blocks}, indent=2) + "\n")


if __name__ == "__main__":
    main()
