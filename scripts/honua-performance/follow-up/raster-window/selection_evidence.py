#!/usr/bin/env python3
"""Archive and independently recompute the paired ImageServer selection experiment."""
import argparse
import math
from pathlib import Path

from evidence import compare, pack, read
from experiment import write_json
from primary_evidence import statement_per_request
from replay_http import summarize

SHAPES = ("medium", "hd512", "native256")
ARMS = ("baseline", "candidate")
SOURCE_SHA256 = "24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b"
REVISIONS = {"baseline": "346dbd05c86dd2aa2ac4497b37f5608808af21d8",
             "candidate": "3c69460caee0e703fcb38aaf2b9eb7473a354e76"}


def verify_block(block, products):
    rows = block["rows"]
    if (block["clients"] != 2 or tuple(block["shapes"]) != SHAPES or len(rows) != 72
            or block["warmup"]["n"] != 6 or block["warmup"]["errors"] or block["summary"] != summarize(rows)
            or block["summary"]["errors"] or block["rps"] != len(rows) / block["elapsed_s"]):
        raise ValueError("unexpected clients, workload, errors, latency summary or throughput")
    for stage in ("selection_sql_window", "export_sql_window"):
        if statement_per_request(block, stage, "calls") != 1:
            raise ValueError(f"{stage}: expected one statement per measured ImageServer request")
    for shape in SHAPES:
        sample = [row for row in rows if row["shape"] == shape]
        product = products[shape]
        if len(sample) != 24 or summarize(sample) != block["by_shape"][shape]:
            raise ValueError(f"incorrect count or distribution for {shape}")
        for row in sample:
            if (row["status"] != 200 or row["mime"] != "image/tiff" or row["bytes"] != product["bytes"]
                    or row["sha256"] != product["tiff_sha256"] or not 0 < row["headers_ms"] <= row["ms"]):
                raise ValueError(f"invalid measured response for {shape}")


def summarize_archive(directory):
    blocks = sorted(read(directory / "http-blocks.json.gz"), key=lambda b: b["utc_start"])
    resources = read(directory / "resources.json")
    for arm, revision in REVISIONS.items():
        image = resources[arm]
        if image["labels"]["org.opencontainers.image.revision"] != revision:
            raise ValueError(f"{arm}: unexpected server revision")
        for key in ("cpus", "memory_bytes", "admission_and_cache", "entrypoint"):
            if image[key] != resources["baseline"][key]:
                raise ValueError(f"{arm}: unequal {key}")
    expected = [(p, arm) for p in (1, 2, 3) for arm in (ARMS if p % 2 else reversed(ARMS))]
    if [(b["pair"], b["arm"]) for b in blocks] != expected:
        raise ValueError("expected three complete alternating pairs")
    oracle = read(directory / "oracle.json")
    capture = read(directory / "capture.json.gz")
    if (oracle["baseline"] != oracle["candidate"] or set(oracle["baseline"]) != set(SHAPES)
            or not oracle["source_sha256"] == capture["source_sha256"] == SOURCE_SHA256
            or capture["oracle"]["pixel_mismatches_vs_source"] or capture["oracle"]["mask_mismatches_vs_source"]):
        raise ValueError("source or output mismatch in oracle")
    for shape, product in oracle["baseline"].items():
        source, grid = product["source"], product["decoded"]
        size = 512 if shape == "hd512" else 256
        band = grid["bands"][0]
        if (source["status"] != "aligned" or source["output_size"] != size or grid["crs"] != "EPSG:4326"
                or grid["status"] != "decoded" or len(grid["bands"]) != 1 or band["nodata"] != 0
                or not source["valid_pixels"]
                or band["invalid_pixels"] != size * size - source["valid_pixels"]
                or any(band[k] != v for k, v in source["band"].items())
                or any(abs(a - b) > 5e-9 for a, b in zip(source["transform"], grid["transform"], strict=True))):
            raise ValueError(f"{shape}: archived product differs from native source window")
    for block in blocks:
        verify_block(block, oracle[block["arm"]])
    wcs = sorted(read(directory / "wcs-control.json.gz"), key=lambda b: b["arm"])
    if ([b["arm"] for b in wcs] != list(ARMS) or any(
            b["shapes"] != ["aligned"] or len(b["rows"]) != 1 or not b["rows"][0]["passed"]
            or b["warmup"]["n"] != 1 or b["warmup"]["errors"] for b in wcs)
            or wcs[0]["rows"][0]["sha256"] != wcs[1]["rows"][0]["sha256"]):
        raise ValueError("aligned WCS regression control differs between builds")

    def metric(fn):
        index = {(b["pair"], b["arm"]): fn(b) for b in blocks}
        return compare([[index[(pair, arm)] for arm in ARMS] for pair in (1, 2, 3)])

    output = {"requests": sum(len(b["rows"]) for b in blocks), "warmups": sum(b["warmup"]["n"] for b in blocks),
              "errors": sum(b["summary"]["errors"] for b in blocks),
              "wcs_control_tiff_sha256": wcs[0]["rows"][0]["sha256"],
              "p95_ms": metric(lambda b: b["summary"]["p95_nearest_rank_ms"]),
              "headers_p95_ms": metric(lambda b: sorted(r["headers_ms"] for r in b["rows"])[math.ceil(.95 * len(b["rows"])) - 1]),
              "rps": metric(lambda b: b["rps"]),
              "bytes_per_s": metric(lambda b: sum(r["bytes"] for r in b["rows"]) / b["elapsed_s"]),
              "pixels_per_s": metric(lambda b: sum(oracle["baseline"][r["shape"]]["source"]["output_size"] ** 2
                                                   for r in b["rows"]) / b["elapsed_s"]),
              "per_shape_p95_ms": {s: metric(lambda b, s=s: b["by_shape"][s]["p95_nearest_rank_ms"]) for s in SHAPES},
              "statements_per_http": {}, "relation_toast_accesses_per_http": {}}
    for stage in ("selection_sql_window", "export_sql_window"):
        output["statements_per_http"][stage] = {
            name: metric(lambda b, counters=counters, stage=stage: statement_per_request(b, stage, *counters))
            for name, counters in {"calls": ["calls"], "execution_ms": ["total_exec_time"],
                                   "shared_accesses": ["shared_blks_hit", "shared_blks_read"],
                                   "temp_io": ["temp_blks_read", "temp_blks_written"]}.items()}
    for table in ("raster_data", "raster_blocks"):
        output["relation_toast_accesses_per_http"][table] = metric(
            lambda b, table=table: sum(b["raster_table_window"][table][f"toast_blks_{op}"] for op in ("hit", "read")) / len(b["rows"]))
    plans = read(directory / "selection.json")["samples"]
    if len(plans) != 14 or any(p["rows"] != 1 for p in plans):
        raise ValueError("expected two warmup plans and six pairs returning one row")
    output["paired_explain"] = {}
    for field in ("execution_ms", "shared_hits", "shared_reads"):
        values = {(s["pair"], s["arm"]): s[field] for s in plans if not s["warmup"]}
        output["paired_explain"][field] = compare([[values[(p, a)] for a in ("baseline", "single_band")] for p in range(1, 7)])
    write_json(directory / "summary.json", output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--state", type=Path, help="copy this run into the archive first")
    args = parser.parse_args()
    if args.state:
        args.output.mkdir(parents=True, exist_ok=True)
        for dest, source in (("oracle", "paired/oracle"), ("resources", "resources"), ("selection", "selection")):
            write_json(args.output / f"{dest}.json", read(args.state / f"{source}.json"))
        pack(args.output / "capture.json.gz", read(args.state / "capture.json"))
        pack(args.output / "http-blocks.json.gz", [read(p) for p in sorted((args.state / "paired").glob("pair*.json"))])
        pack(args.output / "wcs-control.json.gz", [read(p) for p in sorted((args.state / "wcs-regression").glob("pair*.json"))])
    summarize_archive(args.output)


if __name__ == "__main__":
    main()
