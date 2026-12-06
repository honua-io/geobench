#!/usr/bin/env python3
"""Locate boundary failures in the captured export before any TIFF is decoded."""

import argparse
import gzip
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from guarded_preclip import (
    FIXTURE,
    GUARD,
    WCS_PARAMETER_TYPES,
    prior,
    query_variant,
    sql,
)


def statements(q, offsets):
    q = q.replace('"honua".raster_data', "pg_temp.clip_data").replace(
        '"honua".raster_blocks', "pg_temp.clip_blocks"
    )
    commands = [
        "BEGIN;",
        "SET LOCAL statement_timeout='5s';",
        "SET LOCAL plan_cache_mode='force_custom_plan';",
        FIXTURE,
    ]
    args = WCS_PARAMETER_TYPES
    for name, arm in (("baseline", q), ("candidate", query_variant(q))):
        # All rows here predate the common frame resampling and the TIFF writer.
        frame_source, separator, _ = arm.partition(",\nframe_bounds AS")
        if not separator:
            raise ValueError("expected captured frame source")
        commands.append(
            f"""PREPARE frame_{name}({args}) AS {frame_source}
            SELECT json_build_object('srid',ST_SRID(rast),'width',ST_Width(rast),
               'height',ST_Height(rast),'bands',ST_NumBands(rast),'valid',ST_Count(rast,1,TRUE),
               'origin_x',ST_UpperLeftX(rast),'origin_y',ST_UpperLeftY(rast),
               'guard_eligible_blocks',(SELECT count(*) FROM clip_blocks b WHERE raster_data_id=$4
                AND b.extent && ST_SetSRID(ST_Expand(ST_GeomFromWKB($1,$2),2),0) AND {GUARD}),
               'blocks_overlapping_request',(SELECT count(*) FROM clip_blocks b WHERE raster_data_id=$4
                AND ST_Area(ST_Intersection(b.extent,ST_SetSRID(ST_GeomFromWKB($1,$2),0)))>0))
            FROM frame_source;"""
        )
        # No TIFF decoder and no alteration to the raw export SELECT.
        commands.append(
            f"""PREPARE raw_{name}({args}) AS WITH exported AS MATERIALIZED ({arm})
            SELECT COALESCE((SELECT json_build_object('sha256',encode(sha256(data),'hex'),
                'bytes',octet_length(data),'width',width,'height',height) FROM exported),'null'::json);"""
        )
    for delta in offsets:
        bounds = (24 + delta, 0, 26 + delta, 8)
        binds = f"{prior['rectangle'](bounds)},4326,1,1,4326,32,32"
        for arm in ("baseline", "candidate"):
            for stage in ("frame", "raw"):
                commands.extend(
                    [
                        "SAVEPOINT probe;",
                        r"\set ON_ERROR_STOP off",
                        f"\\echo @@{delta}:{arm}:{stage}",
                        f"EXECUTE {stage}_{arm}({binds});",
                        r"\if :ERROR",
                        r"\set my_state :SQLSTATE",
                        r"\set my_message :LAST_ERROR_MESSAGE",
                        "ROLLBACK TO SAVEPOINT probe;",
                        "SELECT json_build_object('sqlstate',:'my_state','message',:'my_message');",
                        r"\endif",
                        r"\set ON_ERROR_STOP on",
                        "RELEASE SAVEPOINT probe;",
                    ]
                )
    return "\n".join([*commands, "ROLLBACK;"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    capture = json.loads(gzip.decompress(prior["PREVIOUS"].read_bytes()))
    offsets = [
        -1,
        -0.5,
        -0.001,
        0,
        0.001,
        0.49,
        0.5,
        0.51,
        0.999,
        1,
        1.001,
        1.25,
        1.499,
        1.5,
        1.501,
        1.999,
        2,
        2.001,
        3,
    ]
    start = datetime.now(UTC).isoformat()
    raw = sql(args.db, statements(capture["cog-export/native256"]["query"], offsets))
    chunks = re.split(r"^@@(.+)$", raw, flags=re.MULTILINE)
    rows = {k: json.loads(v) for k, v in zip(chunks[1::2], chunks[2::2], strict=True)}
    samples = []
    for delta in offsets:
        sample = {"east_offset_cells": delta}
        for arm in ("baseline", "candidate"):
            sample[arm] = {s: rows[f"{delta}:{arm}:{s}"] for s in ("frame", "raw")}
        samples.append(sample)
    receipt = {
        "started_utc": start,
        "finished_utc": datetime.now(UTC).isoformat(),
        "parent_east": 24,
        "cell_size": 1,
        "y_bounds": [0, 8],
        "request_width": 2,
        "output_size": [32, 32],
        "samples": samples,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    divergent_offsets = [
        sample["east_offset_cells"]
        for sample in samples
        if sample["baseline"]["raw"] != sample["candidate"]["raw"]
    ]
    print(
        json.dumps(
            {"offsets": len(samples), "divergent_export_offsets": divergent_offsets}
        )
    )
    return bool(divergent_offsets)


if __name__ == "__main__":
    raise SystemExit(main())
