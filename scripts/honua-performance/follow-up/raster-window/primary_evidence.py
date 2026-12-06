#!/usr/bin/env python3
"""Archive the raster primary-metadata HTTP comparison and validate its counters offline."""
import argparse
from pathlib import Path

from evidence import compare, pack, read
from experiment import SHAPES, write_json
from replay_http import summarize


def statement_per_request(block, key, *counters):
    return sum(row[counter] for row in block[key].values() for counter in counters) / len(block["rows"])


def verify(block, oracle):
    rows = block["rows"]
    summary = summarize(rows)
    if summary != block["summary"] or summary["n"] != 80 or summary["errors"] or block["warmup"]["errors"]:
        raise ValueError("unexpected measured request count, oracle failure or duration summary")
    if block["clients"] != 2 or block["warmup"]["n"] != 10 or block["rps"] != len(rows) / block["elapsed_s"]:
        raise ValueError("unexpected client count, warmup count or throughput")
    shapes = ["small", "medium", "large", "aligned", "padded"]
    if block["shapes"] != shapes or set(block["by_shape"]) != set(shapes):
        raise ValueError("unexpected measured shapes")
    for shape in shapes:
        subset = [r for r in rows if r["shape"] == shape]
        if len(subset) != 16 or summarize(subset) != block["by_shape"][shape]:
            raise ValueError(f"incorrect request count or latency summary for {shape}")
    for row in rows:
        if (row["status"] != 200 or row["mime"] != "image/tiff" or
                row["sha256"] != oracle["grids"][row["shape"]]["tiff_sha256"]):
            raise ValueError("request failed independent source oracle")
    for stage in ("primary_info_sql_window", "export_sql_window"):
        if statement_per_request(block, stage, "calls") != 1:
            raise ValueError(f"{stage}: expected one statement per measured GetCoverage request")


def summarize_archive(folder):
    blocks = sorted(read(folder / "http-blocks.json.gz"), key=lambda b: b["utc_start"])
    arms = ("baseline", "candidate")
    if [(b["pair"], b["arm"]) for b in blocks] != [
        (1, "baseline"), (1, "candidate"), (2, "candidate"), (2, "baseline"), (3, "baseline"), (3, "candidate")
    ]:
        raise ValueError("expected three alternating pairs")
    oracle = read(folder / "oracle.json")
    if oracle["baseline"] != oracle["candidate"] or set(oracle["baseline"]["grids"]) != set(SHAPES):
        raise ValueError("incomplete or unequal WCS oracle")
    for shape, grid in oracle["baseline"]["grids"].items():
        if (grid["pixels_sha256"] != grid["source_pixels_sha256"] or grid["pixel_mismatches_vs_source"] or
                grid["mask_mismatches_vs_source"] or (grid["height"], grid["width"]) != (256, 256)):
            raise ValueError(f"{shape} differs from source")
    if "wcs2_grid" in oracle["baseline"]:
        grid = oracle["baseline"]["wcs2_grid"]["grid"]
        aligned = oracle["baseline"]["grids"]["aligned"]
        if (grid["pixel_mismatches_vs_source"] or grid["mask_mismatches_vs_source"] or
                any(grid[key] != aligned[key] for key in ("width", "height", "srid", "nodata", "pixels_sha256", "mask_sha256"))):
            raise ValueError("WCS 2 aligned grid differs from the aligned source reference")
    for block in blocks:
        verify(block, oracle[block["arm"]])

    def metric(fn):
        pairs = [{b["arm"]: fn(b) for b in blocks if b["pair"] == p} for p in (1, 2, 3)]
        return compare([[p[arm] for arm in arms] for p in pairs])

    output = {
        "requests": sum(len(b["rows"]) for b in blocks),
        "warmups": sum(b["warmup"]["n"] for b in blocks),
        "p95_ms": metric(lambda b: b["summary"]["p95_nearest_rank_ms"]),
        "rps": metric(lambda b: b["rps"]),
        "per_shape_p95_ms": {
            s: metric(lambda b, s=s: b["by_shape"][s]["p95_nearest_rank_ms"]) for s in blocks[0]["shapes"]
        },
        "statements_per_http": {}, "relation_toast_accesses_per_http": {},
    }
    for stage in ("primary_info_sql_window", "export_sql_window"):
        output["statements_per_http"][stage] = {
            k: metric(lambda b, fields=fields, stage=stage: statement_per_request(b, stage, *fields))
            for k, fields in {
                "calls": ["calls"], "execution_ms": ["total_exec_time"],
                "shared_accesses": ["shared_blks_hit", "shared_blks_read"],
                "temp_io": ["temp_blks_read", "temp_blks_written"],
            }.items()
        }
    for table in ("raster_data", "raster_blocks"):
        output["relation_toast_accesses_per_http"][table] = metric(
            lambda b, table=table: sum(b["raster_table_window"][table][f"toast_blks_{op}"] for op in ("hit", "read"))
            / len(b["rows"]))
    write_json(folder / "summary.json", output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--state", type=Path, help="archive this run before summarizing")
    args = parser.parse_args()
    if args.state:
        args.output.mkdir(parents=True, exist_ok=True)
        for name in ("oracle", "resources"):
            write_json(args.output / f"{name}.json", read(args.state / f"{name}.json"))
        pack(args.output / "http-blocks.json.gz", [read(p) for p in sorted((args.state / "paired").glob("pair*.json"))])
    summarize_archive(args.output)


if __name__ == "__main__":
    main()
