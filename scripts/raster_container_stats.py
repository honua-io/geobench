"""Summarize Docker CLI samples whose recorded timestamps fall inside a raster suite."""

import json
import re
from datetime import datetime
from itertools import pairwise
from typing import NamedTuple


class Sample(NamedTuple):
    offset: float
    container: str
    memory: int
    io: tuple[int, int] | None


def byte_count(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmgtp]?)(i?)b", value.strip(), re.IGNORECASE)
    if not match:
        raise ValueError("unrecognized Docker byte unit")
    count, prefix, binary = match.groups()
    exponent = " kmgtp".index(prefix.lower()) if prefix else 0
    return round(float(count) * (1024 if binary else 1000) ** exponent)


def size_pair(value):
    left, right = value.split("/")
    return byte_count(left), byte_count(right)


def summarize_samples(samples):
    result = {
        "samples": len(samples),
        "first_offset_seconds": round(samples[0].offset, 3),
        "last_offset_seconds": round(samples[-1].offset, 3),
        "sampled_peak_memory_bytes": max(s.memory for s in samples),
    }
    # A restarted container or decreasing counters breaks the device-I/O interval.
    if len(samples) > 1 and all(
        a.offset < b.offset and a.container == b.container and a.io is not None and b.io is not None
        and all(x <= y for x, y in zip(a.io, b.io))
        for a, b in pairwise(samples)
    ):
        first, last = samples[0].io, samples[-1].io
        result.update(sampled_block_read_bytes=last[0] - first[0], sampled_block_write_bytes=last[1] - first[1])
    return result


def sampled_resources(path, server, start, end):
    try:
        start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if not (start.tzinfo and end.tzinfo and start < end):
            return {}
        stream = path.open()
    except (OSError, TypeError, ValueError):
        return {}
    roles = {"server": server, "database": f"postgis-{server}"}
    samples = {role: [] for role in roles}
    with stream:
        for line in stream:
            try:
                event = json.loads(line)
                at = datetime.fromisoformat(event["sampledAt"])
                if event["server"] != server or not start <= at <= end:
                    continue
                offset = (at - start).total_seconds()
                stats = {s["Container"]: s for s in event["dockerStats"] if isinstance(s, dict) and s.get("Container")}
                services = event["services"]
                if not isinstance(services, dict):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            for role, name in roles.items():
                container = services.get(name)
                entry = stats.get(container) if isinstance(container, str) else None
                if entry is None:
                    continue
                try:
                    memory, limit = size_pair(entry.get("MemUsage") or "")
                except (AttributeError, TypeError, ValueError):
                    continue
                if not limit:  # Docker can report 0B / 0B during container exit.
                    continue
                try:
                    io = size_pair(entry.get("BlockIO") or "")
                except (AttributeError, TypeError, ValueError):
                    io = None
                samples[role].append(Sample(offset, container, memory, io))
    if not any(samples.values()):
        return {}
    return {"window_seconds": round((end - start).total_seconds(), 3),
            **{role: summarize_samples(rows) for role, rows in samples.items() if rows}}
