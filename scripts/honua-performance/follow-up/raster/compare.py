"""Compare scalar and batched ImageServer SQL from a candidate Honua checkout."""

import argparse
import json
import os
import re
import statistics
import struct
import time
from pathlib import Path

import psycopg


def statement(source, anchor):
    # Read the same SQL templates the store executes for the fixtures below.
    body = source.split(anchor, 1)[1].split('command.CommandText = $"""', 1)[1].split('""";', 1)[0]
    return re.sub(r"@(\w+)", r"%(\1)s", body.replace("{_rasterDataTable}", "raster_data"))


def native_window(raster_dir, sample_point):
    source = (raster_dir / "RasterBlockSql.cs").read_text()
    window = source.split("private string Window(", 1)[1].split('return $"""', 1)[1].split('""";', 1)[0]
    # Expand NativeWindow("rd", samplePoint), which selects the native (factor 1) blocks.
    values = {
        "geometry": sample_point, "rasterSrid": "ST_SRID(rd.raster)", "row": "rd", "factor": "1",
        "margin": re.search(r"const int WindowMarginCells = (\d+);", source)[1],
        "segments": re.search(r"const int WindowEdgeSegments = (\d+);", source)[1],
        "_blocksTable": "pg_temp.raster_blocks", "_restoreNoDataFunction": "pg_temp.restore_block_nodata",
    }
    return re.sub(r"{(\w+)}", lambda match: values[match[1]], window)


def identify_statement(store, raster_dir):
    sample_point = "ST_SetSRID(ST_MakePoint(%(x)s::float8, %(y)s::float8), %(pointSrid)s)"
    identify = statement(store, "public async Task<PixelValueResult> IdentifyAsync(")
    block_window = '{_blocks.NativeWindow("rd", samplePoint)}'
    block_aware = block_window in identify
    if block_aware:
        identify = identify.replace(block_window, native_window(raster_dir, sample_point))
    identify = identify.replace("{rasterExpr}", "identify_source.pixels" if block_aware else "raster")
    return identify.replace("{samplePoint}", sample_point), block_aware


def compare(db, scalar_dir, batch_dir, distinct_pixels, point_counts, trials):
    store = (scalar_dir / "PostgresRasterStore.cs").read_text()
    samples = (batch_dir / "PostgresRasterStore.PointSamples.cs").read_text()
    select = statement(store, "const string layerWhereClause").replace(
        r'{string.Join("\n  AND ", candidateWhereClauses)}',
        "layer_id = %(layerId)s AND ST_Intersects(ST_ConvexHull(raster), "
        "ST_Transform(ST_GeomFromWKB(%(selectionGeom)s, %(selectionGeomSrid)s), ST_SRID(raster)))",
    ).replace("{timestampCte}", "").replace("{timestampWhereClause}", "")
    read_srid = statement(store, "private async Task<int?> ReadRasterSridAsync(")
    identify, block_aware = identify_statement(store, scalar_dir)
    batch = statement(samples, "var command = connection.CreateCommand();")
    batch_params = {"layerId": 1, "srid": 4326}
    if "%(maxDimension)s" in batch:
        batch_params["maxDimension"] = int(re.search(r"const int MaxDirectSampleDimension = (\d+);", samples)[1])

    def scalar(xs, ys):
        output = []
        for x, y in zip(xs, ys, strict=True):
            params = {"layerId": 1, "selectionGeom": struct.pack("<BIdd", 1, 1, x, y), "selectionGeomSrid": 4326}
            (raster,) = db.execute(select, params).fetchall()
            params = {"layerId": 1, "rasterId": raster[0]}
            (srid,) = db.execute(read_srid, params).fetchone()
            values = db.execute(identify, {**params, "x": x, "y": y, "pointSrid": srid})
            output.append((raster[0], float(raster[11]), [value for _, value in values]))
        return output

    def batched(xs, ys):
        rows = db.execute(batch, {**batch_params, "xs": xs, "ys": ys})
        return [(raster_id, resolution, values) for _, raster_id, resolution, values in sorted(rows)]

    metadata = {"versions": db.execute("SELECT version(), postgis_lib_version()").fetchone()}
    if block_aware:
        blocks = db.execute("SELECT overview_factor, ST_Width(rast), ST_Height(rast), ST_NumBands(rast) "
                            "FROM pg_temp.raster_blocks").fetchall()
        if blocks != [(1, 256, 256, 2)]:
            raise ValueError(f"Expected a single native 256x256 two-band block, got {blocks}")
        metadata["scalar_source"] = "native_window_blocks"
    if distinct_pixels:
        metadata["fixture"] = "distinct_pixels"
    print(json.dumps(metadata))
    for points in point_counts:
        xs = [float(i % 250) + 0.5 for i in range(points)]
        ys = [float(17 * i % 250) + 0.5 for i in range(points)]
        if distinct_pixels:
            # Shift each 250-point cycle by one row while retaining the original first cycle.
            ys = [float((17 * i + i // 250) % 250) + 0.5 for i in range(points)]
            if len(set(zip(xs, ys, strict=True))) != points:
                raise ValueError(f"Distinct-pixel fixture repeated a pixel at size {points}")
        methods = {"scalar": scalar, "batch": batched}
        timings = {key: [] for key in methods}
        for trial in range(trials + 1):
            results = {}
            # Untimed warmup, then alternating timed pairs starting scalar-first.
            for label in (methods if trial < 2 or trial % 2 else reversed(methods)):
                start = time.perf_counter()
                results[label] = methods[label](xs, ys)
                if trial:
                    timings[label].append(round((time.perf_counter() - start) * 1000, 3))
            if results["scalar"] != results["batch"] or len(results["batch"]) != points:
                raise ValueError(f"Sample mismatch for {points} points on trial {trial}")
        print(json.dumps({"points": points, "samples_ms": timings,
                          "median_ms": {k: statistics.median(v) for k, v in timings.items()}}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Honua Server checkout containing the batch implementation")
    parser.add_argument("--scalar-checkout", type=Path, help="Read scalar SQL and schema from a different Honua checkout")
    parser.add_argument("--port", type=int, default=os.getenv("SAMPLE_PG_PORT", "64567"))
    parser.add_argument("--distinct-pixels", action="store_true", help="Sample a different pixel for every input point")
    parser.add_argument("--points", type=int, choices=(2, 10, 100, 1000), nargs="+", default=[2, 10, 100, 1000])
    parser.add_argument("--trials", type=int, default=7, help="Timed pairs per size following one warmup pair")
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be at least one")
    scalar_postgres = (args.scalar_checkout or args.checkout) / "src/Honua.Db/Postgres"
    scalar_dir = scalar_postgres / "Features/Raster"
    batch_dir = args.checkout / "src/Honua.Db/Postgres/Features/Raster"
    with psycopg.connect(host="127.0.0.1", port=args.port, user="postgres", dbname="postgres", autocommit=True) as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS postgis_raster")
        db.execute("""CREATE TEMPORARY TABLE raster_data(
            id bigint PRIMARY KEY, layer_id int, name text, raster raster, width int, height int,
            band_count int, pixel_type text, srid int, acquisition_date timestamptz,
            created_at timestamptz, updated_at timestamptz)""")
        migration = scalar_postgres / "Migrations/009_CreateRasterBlocks.sql"
        if migration.exists():
            db.execute(migration.read_text().replace("$HonuaSchema$", "pg_temp"))
        db.execute("""INSERT INTO raster_data SELECT 1,1,'sample',ST_AddBand(ST_AddBand(
            ST_MakeEmptyRaster(256,256,0,256,1,-1,0,0,4326),'8BUI'::text,31,255),'8BUI'::text,72,255),
            256,256,2,'8BUI',4326,now(),now(),now()""")
        db.execute("ANALYZE raster_data")
        if migration.exists():
            db.execute("ANALYZE pg_temp.raster_blocks")
        compare(db, scalar_dir, batch_dir, args.distinct_pixels, args.points, args.trials)


if __name__ == "__main__":
    main()
