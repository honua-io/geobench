#!/usr/bin/env python3
"""Capture ImageServer export selection and compare two PostgreSQL metadata projections."""
import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import rasterio
from experiment import SHAPES, logged_query, sql, statement_logging, write_json
from verify import compare


def capture(args):
    bounds = ",".join(map(str, SHAPES["aligned"]))
    params = {"bbox": bounds, "bboxSR": 4326, "imageSR": 4326, "size": "256,256",
              "interpolation": "RSP_NearestNeighbor", "format": "tiff", "f": "image"}
    url = f"{args.base.rstrip('/')}/rest/services/default/ImageServer/exportImage?{urlencode(params)}"
    with statement_logging(args.db):
        start = datetime.now(UTC).isoformat()
        with urlopen(url, timeout=60) as response:
            if response.status != 200 or response.headers.get_content_type() != "image/tiff":
                raise ValueError(f"Expected an ImageServer TIFF, received {response.status} {response.headers.get_content_type()}")
            raster = args.output / "aligned.tif"
            raster.write_bytes(response.read())
        entry = logged_query(args.db, start, "WITH candidate AS (")
    with rasterio.open(args.source) as src:
        oracle = compare(src, raster, "aligned")
    if oracle["pixel_mismatches_vs_source"] or oracle["mask_mismatches_vs_source"]:
        raise ValueError("ImageServer export differs from the aligned source window")
    return {"statement": entry, "oracle": oracle, "source_sha256": hashlib.sha256(args.source.read_bytes()).hexdigest()}


def projections(query):
    expression = (r"\(SELECT bool_and\(ST_BandNoDataValue\(raster, band\) IS NOT DISTINCT FROM "
                  r"ST_BandNoDataValue\(raster, 1\)\)\s+FROM generate_series\(1, ST_NumBands\(raster\)\) band\)")
    candidate, count = re.subn(expression, r"CASE WHEN ST_NumBands(raster) = 1 THEN TRUE ELSE \g<0> END", query)
    if count != 1:
        raise ValueError("Expected one all-band NoData comparison in the selection SQL")
    return {"baseline": query, "single_band": candidate}


def observe(db, statement):
    arms = projections(statement["query"])
    params = ", ".join(statement["parameters"])
    commands = []
    for arm, query in arms.items():
        commands += [f"PREPARE {arm} AS {query};",
                     f"PREPARE {arm}_rows AS SELECT coalesce(json_agg(t), '[]'::json) FROM ({query}) t;"]
    output_order = []
    for arm in arms:
        commands.extend([r"\echo @result", f"EXECUTE {arm}_rows({params});"])
        output_order.append(("rows", arm))
    for pair in range(7):
        for arm in (tuple(arms) if pair % 2 == 0 else tuple(reversed(arms))):
            commands.extend([r"\echo @result", f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) EXECUTE {arm}({params});"])
            output_order.append((pair, arm))

    results = sql(db, "\n".join(commands)).split("@result\n")[1:]
    rows, samples = {}, []
    for (pair, arm), raw in zip(output_order, results, strict=True):
        result = json.loads(raw)
        if pair == "rows":
            rows[arm] = result
        else:
            plan = result[0]["Plan"]
            samples.append({"pair": pair, "warmup": pair == 0, "arm": arm,
                            "execution_ms": result[0]["Execution Time"], "planning_ms": result[0]["Planning Time"],
                            "rows": plan["Actual Rows"], "shared_hits": plan["Shared Hit Blocks"],
                            "shared_reads": plan["Shared Read Blocks"]})
    if len(rows["baseline"]) != 1 or rows["baseline"] != rows["single_band"]:
        raise ValueError("Expected the same complete metadata row in both projections")
    return {"metadata_row": rows["baseline"][0], "samples": samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Honua root URL on the disposable fixture")
    parser.add_argument("--db", required=True, help="dedicated PostgreSQL container")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    receipt = capture(args)
    write_json(args.output / "capture.json", receipt)
    write_json(args.output / "selection.json", observe(args.db, receipt["statement"]))


if __name__ == "__main__":
    main()
