"""Compare a single native Identify SQL statement between two block-aware Honua checkouts."""

import argparse
import json
import os
import statistics
import time
from pathlib import Path

import psycopg
from compare import identify_statement


def statement_from(checkout):
    directory = checkout / "src/Honua.Db/Postgres/Features/Raster"
    statement, block_aware = identify_statement((directory / "PostgresRasterStore.cs").read_text(), directory)
    if not block_aware:
        raise ValueError(f"Expected a block-aware Identify statement in {checkout}")
    return statement


def seed(db, size, bands):
    rast = "ST_MakeEmptyRaster(%(size)s::integer, %(size)s::integer, 0, %(size)s, 1, -1, 0, 0, 4326)"
    for band in range(1, bands + 1):
        rast = f"ST_AddBand({rast}, '8BUI'::text, {band * 31}, 255)"
    db.execute(f"INSERT INTO raster_data (id, layer_id, raster) VALUES (1, 1, {rast})", {"size": size})
    db.execute("ANALYZE raster_data")
    db.execute("ANALYZE pg_temp.raster_blocks")


def block_scans(plan):
    if plan.get("Relation Name") == "raster_blocks":
        yield [plan["Actual Loops"], plan["Actual Rows"]]
    for child in plan.get("Plans", []):
        yield from block_scans(child)


def measure(db, sql, size, bands, trials):
    # The centre of a 512x512 source touches the four adjacent 256x256 blocks.
    params = {"layerId": 1, "rasterId": 1, "x": size / 2 + 0.5, "y": size / 2 + 0.5, "pointSrid": 4326}
    expected = [(band, float(31 * band)) for band in range(1, bands + 1)]
    timings = {label: [] for label in sql}
    for trial in range(trials + 1):
        for label in (sql if trial < 2 or trial % 2 else reversed(sql)):
            start = time.perf_counter()
            rows = db.execute(sql[label], params).fetchall()
            elapsed = (time.perf_counter() - start) * 1000
            if rows != expected:
                raise ValueError(f"{label} returned {rows}, expected {expected}")
            if trial:
                timings[label].append(round(elapsed, 3))
    scans = {}
    for label, query in sql.items():
        plan = db.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params).fetchone()[0][0]["Plan"]
        scans[label] = list(block_scans(plan))
        outside = db.execute(query, {**params, "x": -20.0}).fetchall()
        if outside != [(band, None) for band in range(1, bands + 1)]:
            raise ValueError(f"{label} returned {outside} outside coverage")
    if scans["candidate"] != [[1, (size // 256) ** 2]]:
        raise ValueError(f"Expected one scan of every intersected block, got {scans['candidate']}")
    return {"width": size, "height": size, "bands": bands, "block_scan_loops_and_rows": scans,
            "samples_ms": timings, "median_ms": {label: statistics.median(ms) for label, ms in timings.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--port", type=int, default=os.getenv("SAMPLE_PG_PORT", "64567"))
    parser.add_argument("--trials", type=int, default=7)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be at least one")
    sql = {label: statement_from(getattr(args, label)) for label in ("baseline", "candidate")}
    migration = args.baseline / "src/Honua.Db/Postgres/Migrations/009_CreateRasterBlocks.sql"
    with psycopg.connect(host="127.0.0.1", port=args.port, user="postgres", dbname="postgres", autocommit=True) as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS postgis_raster")
        db.execute("""CREATE TEMP TABLE raster_data (id bigint PRIMARY KEY, layer_id int, raster raster NOT NULL,
                      band_count int GENERATED ALWAYS AS (ST_NumBands(raster)) STORED)""")
        db.execute("ALTER TABLE raster_data ALTER COLUMN raster SET STORAGE EXTERNAL")
        db.execute(migration.read_text().replace("$HonuaSchema$", "pg_temp"))
        print(json.dumps({"versions": db.execute("SELECT version(), postgis_lib_version()").fetchone()}))
        for size, bands in ((256, 1), (256, 2), (256, 4), (512, 2)):
            db.execute("TRUNCATE raster_data CASCADE")
            seed(db, size, bands)
            print(json.dumps(measure(db, sql, size, bands, args.trials)), flush=True)


if __name__ == "__main__":
    main()
