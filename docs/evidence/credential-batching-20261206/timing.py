"""Reproduce the HTTP phase and source SQL means from the original credential campaign."""

import argparse
import csv
import hashlib
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
HTTP_PHASES = ("duration", "sending", "waiting", "receiving")
SOURCE = ("source_page", "source_full_count")


def phase_means(path, receipt):
    totals = defaultdict(float)
    counts = defaultdict(int)
    digest = hashlib.sha256()
    with path.open("rb") as samples:
        for line in samples:
            digest.update(line)
            if (
                not line.startswith(b'{"metric":"http_req_')
                or b'"scenario":"feature"' not in line
            ):
                continue
            row = json.loads(line)
            phase = row["metric"].removeprefix("http_req_")
            if phase not in HTTP_PHASES or row["type"] != "Point":
                continue
            point = row["data"]
            if point["tags"]["status"] != "200" or not math.isfinite(point["value"]):
                raise ValueError(f"{path}: invalid HTTP phase sample")
            totals[phase] += point["value"]
            counts[phase] += 1
    if digest.hexdigest() != receipt["sha256"]["measurement.jsonl"]:
        raise ValueError(f"{path}: measurement digest mismatch")
    expected = receipt["measurement"]["counts"]["completed"]
    if any(counts[phase] != expected for phase in HTTP_PHASES):
        raise ValueError(f"{path}: expected one sample per completion for every phase")
    if not math.isclose(
        totals["duration"], sum(totals[p] for p in HTTP_PHASES[1:]), abs_tol=0.001
    ):
        raise ValueError(f"{path}: HTTP phase totals differ from duration")
    return [round(totals[p] / expected, 4) for p in HTTP_PHASES]


def emit(campaign):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        [
            "block",
            "completed",
            *[f"http_{p}_mean_ms" for p in HTTP_PHASES],
            "source_page_ms_per_get",
            "source_count_ms_per_get",
            "source_shared_hits_per_get",
            "source_shared_reads",
            "temp_reads_and_writes",
        ]
    )
    for block in sorted((HERE / "blocks").iterdir()):
        receipt = json.loads((block / "summary.json").read_text())
        sql = json.loads((block / "sql-diff.json").read_text())
        phases = phase_means(
            campaign / "blocks" / block.name / "measurement.jsonl", receipt
        )
        gets = receipt["sql_window_http_requests"]
        if gets != receipt["measurement"]["counts"]["completed"] + 1:
            raise ValueError(f"{block}: expected one additional GET for process setup")
        sources = [sql[k] for k in SOURCE if k in sql]
        if any(s["calls"] != gets for s in sources) or "source_page" not in sql:
            raise ValueError(f"{block}: source call count differs from SQL window GETs")
        duration = [
            round((s["total_exec_time"] + s["total_plan_time"]) / gets, 4)
            for s in sources
        ]
        writer.writerow(
            [
                block.name,
                gets - 1,
                *phases,
                duration[0],
                duration[1] if len(sources) > 1 else "",
                round(sum(s["shared_blks_hit"] for s in sources) / gets, 4),
                sum(s["shared_blks_read"] for s in sources),
                sum(s["temp_blks_read"] + s["temp_blks_written"] for s in sources),
            ]
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    emit(parser.parse_args().campaign)
