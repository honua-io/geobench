#!/usr/bin/env python3
"""Check WCS interpolation, native grid and missing-block behavior on both revisions."""
import argparse
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import numpy as np
import rasterio
from experiment import (
    SHAPES,
    WCS_PARAMETER_TYPES,
    alter,
    discover,
    sql,
    walk,
    write_json,
)
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject
from replay_http import delta, table_snapshot
from verify import digest


def check_http(base, coverage, src, name, bounds, size, algorithm):
    left, bottom, right, top = bounds
    w, h = size
    query = [("SERVICE", "WCS"), ("VERSION", "2.0.1"), ("REQUEST", "GetCoverage"),
             ("COVERAGEID", coverage), ("FORMAT", "image/tiff"),
             ("SUBSET", f"Long({left},{right})"), ("SUBSET", f"Lat({bottom},{top})"),
             ("SCALESIZE", f"x({w}),y({h})"), ("INTERPOLATION", algorithm)]
    path = "/ogc/services/default/wcs?" + urlencode(query)
    with urlopen(Request(base.rstrip("/") + path, headers={"Accept-Encoding": "identity"}), timeout=120) as response:
        body = response.read()
        if response.status != 200 or response.headers.get_content_type() != "image/tiff":
            raise ValueError(f"{name}: {response.status}, {body[:300]!r}")
    grid = from_bounds(*bounds, w, h)
    with MemoryFile(body) as mem, mem.open() as ds:
        assert ds.crs == src.crs and (ds.width, ds.height, ds.count, ds.nodata, ds.dtypes) == (w, h, 1, src.nodata, src.dtypes)
        actual = ds.read(1)
        mask = ds.read_masks(1)
        result = {"name": name, "request_path": path, "grid": list(ds.transform)[:6],
                  "requested_grid": list(grid)[:6], "size": [w, h],
                  "requested_grid_matches": all(abs(x - y) <= abs(grid.a) * 1e-8 for x, y in zip(ds.transform, grid)),
                  "tiff_sha256": hashlib.sha256(body).hexdigest(), "pixels_sha256": digest(actual),
                  "mask_sha256": digest(mask)}
        for label, transform in (("requested_grid_source", grid), ("returned_grid_source", ds.transform)):
            expected = np.zeros((h, w), dtype=src.dtypes[0])
            reproject(source=rasterio.band(src, 1), destination=expected, src_transform=src.transform,
                      src_crs=src.crs, src_nodata=src.nodata, dst_transform=transform, dst_crs=src.crs,
                      dst_nodata=src.nodata, resampling=getattr(Resampling, algorithm), ERROR_THRESHOLD=0)
            result[label] = {"sha256": digest(expected), "different_pixels": int(np.count_nonzero(actual != expected)),
                            "largest_error": int(np.max(np.abs(actual.astype("int32") - expected.astype("int32")))),
                            "different_mask_pixels": int(np.count_nonzero((mask == 0) != (expected == src.nodata)))}
        return result


def missing_blocks(db, captures):
    # Both real prepared statements observe the same missing-native-block fixture in a single rolled-back transaction.
    start = ("SELECT count(*) FROM honua.raster_blocks WHERE overview_factor=1 AND raster_data_id="
             "(SELECT id FROM honua.raster_data WHERE name='bench_raster')")
    statements = ["BEGIN", start, ("DELETE FROM honua.raster_blocks WHERE overview_factor=1 AND raster_data_id="
                  "(SELECT id FROM honua.raster_data WHERE name='bench_raster')"), start,
                  "SELECT ST_Value(raster, 1, 20, 20) FROM honua.raster_data WHERE name='bench_raster'"]
    for arm, capture in captures.items():
        item = json.loads((capture / "small.json").read_text())
        values = ", ".join(item["parameters"])
        statements.extend([f"PREPARE {arm}({WCS_PARAMETER_TYPES}) AS SELECT count(*) FROM ({item['query']}) AS t",
                           f"EXECUTE {arm}({values})"])
    statements.extend(["ROLLBACK", start])
    values = [int(i) for i in sql(db, ";\n".join(statements) + ";").splitlines()]
    keys = ("before_native_blocks", "during_native_blocks", "monolithic_sample_at_20_20",
            "baseline_rows", "candidate_rows", "restored_native_blocks")
    result = dict(zip(keys, values, strict=True))
    assert values == [435, 0, 39, 0, 0, 435], result
    return result


def exact_frame(db, captures):
    # Retain one native 256-square block to expose the exact-frame CASE even with the one-cell clip halo.
    row = json.loads(sql(db, """SELECT row_to_json(t) FROM (
        SELECT b.id, encode(ST_AsBinary(ST_Envelope(b.rast)), 'hex') AS envelope,
               ST_Width(b.rast) AS w, ST_Height(b.rast) AS h FROM honua.raster_blocks b
        WHERE b.overview_factor=1 AND ST_Width(b.rast)=256 AND ST_Height(b.rast)=256
        ORDER BY b.id LIMIT 1) t"""))
    arms = {}
    for arm, capture in captures.items():
        item = json.loads((capture / "small.json").read_text())
        params = item["parameters"].copy()
        params[0] = f"decode('{row['envelope']}', 'hex')"
        params[-2:] = [str(row['w']), str(row['h'])]
        args = ", ".join(params)
        setup = (f"BEGIN; DELETE FROM honua.raster_blocks WHERE overview_factor=1 AND id <> {int(row['id'])}; "
                 f"PREPARE export({WCS_PARAMETER_TYPES}) AS {item['query']}; ")
        plan = json.loads(sql(db, setup + f"EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) EXECUTE export({args}); ROLLBACK;"))[0]
        canvas = [n["Actual Loops"] for n in walk(plan["Plan"]) if n.get("Subplan Name") == "CTE frame_clipped"]
        verify = (f"PREPARE digest({WCS_PARAMETER_TYPES}) AS SELECT row_to_json(t) FROM "
                  f"(SELECT md5(data),width,height,srid,band_count,xmin,ymin,xmax,ymax FROM ({item['query']}) x) t;")
        digest_row = json.loads(sql(db, setup + verify + f"EXECUTE digest({args}); ROLLBACK;"))
        assert canvas and sum(canvas) == 0, canvas
        arms[arm] = {"canvas_clip_loops": sum(canvas), "output": digest_row}
    assert arms["baseline"] == arms["candidate"]
    return {"single_native_block_id": row["id"], "arms": arms}


def source_reads(db, captures):
    # Fresh, short-lived backends flush their own pg_statio counters at exit. Only this study uses the DB.
    row_filter = " FROM honua.raster_data WHERE name = 'bench_raster'"
    layer_id = int(sql(db, "SELECT layer_id" + row_filter))
    primary = Path(__file__).with_name("primary-info.sql").read_text()
    statements = {
        "primary_metadata": f"PREPARE info(integer) AS {primary}; EXECUTE info({layer_id})",
        "catalog_id": "SELECT id" + row_filter,
        "header_srid": "SELECT ST_SRID(raster)" + row_filter,
        "header_scales": "SELECT ST_ScaleX(raster),ST_SkewX(raster),ST_ScaleY(raster),ST_SkewY(raster)" + row_filter,
        "one_band_nodata": "SELECT ST_BandNoDataValue(raster, 1)" + row_filter,
        "header_envelope": "SELECT ST_AsText(ST_Envelope(raster))" + row_filter,
        "sample": "SELECT ST_Value(raster, 1, 20, 20)" + row_filter,
    }
    for arm, capture in captures.items():
        item = json.loads((capture / "small.json").read_text())
        statements[f"{arm}_small_export"] = (f"PREPARE p({WCS_PARAMETER_TYPES}) AS SELECT md5(data),width,height,"
            f"srid,band_count,xmin,ymin,xmax,ymax FROM ({item['query']}) t; EXECUTE p({', '.join(item['parameters'])})")
    time.sleep(1.1)
    output = {}
    for name, statement in statements.items():
        before = table_snapshot(db)
        start = time.perf_counter()
        reply = sql(db, "\\timing on\n" + statement + ";")
        wall_ms = 1000 * (time.perf_counter() - start)
        lines = reply.splitlines()
        timings = [float(m.group(1)) for line in lines if (m := re.match(r"^Time: ([0-9.]+) ms", line))]
        assert timings, reply
        output[name] = {"result": "\n".join(line for line in lines if not line.startswith("Time:")),
                        "psql_execute_ms": timings[-1], "docker_exec_wall_ms": wall_ms,
                        "delta": delta(before, table_snapshot(db))}
    return output


def verify_controls(report):
    # The six original workload windows have an independent exact-source oracle. These cases also audit
    # existing differences between Honua and a full-source rasterio resample, and enforce parity across revisions.
    assert report["http"]["baseline"] == report["http"]["candidate"]
    rows = {r["name"]: r for r in report["http"]["baseline"]}
    for name in ("identity", "one_cell"):
        assert rows[name]["requested_grid_matches"] and rows[name]["requested_grid_source"]["different_pixels"] == 0
    for prefix in ("aligned", "off_grid"):
        assert rows[prefix + "_nearest"]["pixels_sha256"] != rows[prefix + "_bilinear"]["pixels_sha256"]
    nearest = rows["aligned_nearest"]["returned_grid_source"]
    bilinear = rows["aligned_bilinear"]["returned_grid_source"]
    assert nearest["different_pixels"] == nearest["different_mask_pixels"] == 0
    assert bilinear["largest_error"] <= 1 and bilinear["different_mask_pixels"] == 0
    for name in ("off_grid_nearest", "off_grid_bilinear"):
        assert not rows[name]["requested_grid_matches"]
    report["verified"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("baseline", "candidate", "db"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--baseline-capture", default="probe")
    parser.add_argument("--candidate-capture", default="candidate")
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    captures = {"baseline": args.state / args.baseline_capture, "candidate": args.state / args.candidate_capture}
    for shape in SHAPES:
        base, changed = (json.loads((capture / f"{shape}.json").read_text()) for capture in captures.values())
        assert changed["parameters"] == base["parameters"] and changed["query"] == alter(base["query"], "both-once")
    areas = [("identity", (-20, 20, -19, 21), (20, 20), "nearest"),
             ("one_cell", (-20, 20, -19.95, 20.05), (1, 1), "nearest"),
             ("aligned_nearest", (-20, 20, -19.1, 20.9), (57, 55), "nearest"),
             ("aligned_bilinear", (-20, 20, -19.1, 20.9), (57, 55), "bilinear"),
             ("off_grid_nearest", (-20.011, 20.011, -19.111, 20.911), (57, 55), "nearest"),
             ("off_grid_bilinear", (-20.011, 20.011, -19.111, 20.911), (57, 55), "bilinear")]
    report = {"exact_sql_and_parameter_match": list(SHAPES), "http": {}}
    receipt = args.state / "controls.json"
    for key, check in (("missing_native_block_sql", missing_blocks), ("exact_frame_sql", exact_frame),
                       ("isolated_reads", source_reads)):
        report[key] = check(args.db, captures)
        write_json(receipt, report)
    with rasterio.open(args.source) as src:
        for arm in captures:
            base = getattr(args, arm)
            coverage = discover(base)
            rows = report["http"][arm] = []
            for case in areas:
                rows.append(check_http(base, coverage, src, *case))
                write_json(receipt, report)
    verify_controls(report)
    write_json(receipt, report)


if __name__ == "__main__":
    main()
