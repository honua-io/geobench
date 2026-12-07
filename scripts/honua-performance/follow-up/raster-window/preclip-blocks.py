#!/usr/bin/env python3
"""Compare full-row raster SQL with conservative source-block clipping before union."""

import argparse
import gzip
import hashlib
import json
import os
import re
import struct
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

from experiment import WCS_PARAMETER_TYPES, sql

ROOT = Path(__file__).resolve().parents[4]
# The capture is kept with the evidence on the campaign branch; point this at a downloaded copy.
PREVIOUS = Path(os.environ.get(
    "GEOBENCH_RASTER_PUBLIC_SQL", ROOT / "docs/evidence/raster-cumulative-stages-20261206/public-sql.json.gz"))
HALO = "ST_Expand(window_level.geom, 2 * window_level.cell * window_level.factor)"
LEVEL = """window_level AS (
     SELECT 1 AS factor, window_request.geom, window_request.cell
     FROM window_request
 )"""
ONCE = """window_level AS MATERIALIZED (
     SELECT 1 AS factor, ST_Expand(window_request.geom, 2 * window_request.cell) AS halo
     FROM window_request
 )"""
ARMS = ("current", "halo_once", "preclip")
COLS = "width,height,srid,band_count,xmin,ymin,xmax,ymax"
SYNTHETIC = """
CREATE TEMP TABLE clip_data ON COMMIT DROP AS
  SELECT id,layer_id,raster FROM honua.raster_data WITH NO DATA;
CREATE TEMP TABLE clip_blocks ON COMMIT DROP AS
  SELECT raster_data_id,overview_factor,rast,extent,band_nodata FROM honua.raster_blocks WITH NO DATA;
INSERT INTO clip_data
SELECT id,1,ST_SetValue(ST_SetValue(r,1,8,6,65535),2,8,6,0) FROM (SELECT id,
  ST_SetValues(ST_SetValues(ST_AddBand(ST_AddBand(
    ST_MakeEmptyRaster(16,12,0,8,1,-1,sx,sy,4326),
      '16BUI'::text,0,65535),'16BUI'::text,0,NULL::double precision),
      1,1,1,pixels),2,1,1,pixels) AS r
FROM (VALUES (91,0::float8,0::float8),(92,0.25,0.125)) AS grid(id,sx,sy)
CROSS JOIN LATERAL (SELECT ARRAY(SELECT ARRAY(SELECT ((x+3*y)%7)::float8
  FROM generate_series(1,16) x) FROM generate_series(1,12) y) AS pixels) s) fixture;
INSERT INTO clip_blocks
SELECT id,1,block,ST_SetSRID(ST_Envelope(block),0),ARRAY[65535,NULL]::float8[]
FROM clip_data CROSS JOIN LATERAL ST_Tile(raster,4,4) AS block;
ANALYZE clip_data;
ANALYZE clip_blocks;
"""


def once(q, old, new):
    if q.count(old) != 1:
        raise ValueError(f"Expected one occurrence of {old}")
    return q.replace(old, new)


def queries(q):
    halo = once(once(q, LEVEL, ONCE), HALO, "window_level.halo")
    clip = once(
        halo, "ST_Union(b.rast)", "ST_Union(ST_Clip(b.rast, window_level.halo, TRUE))"
    )
    return {"current": q, "halo_once": halo, "preclip": clip}


def rectangle(bounds):
    x, y, xx, yy = bounds
    vertices = [(x, y), (x, yy), (xx, yy), (xx, y), (x, y)]
    return (
        "'\\x"
        + (
            struct.pack("<BIII", 1, 3, 1, 5)
            + b"".join(struct.pack("<dd", *v) for v in vertices)
        ).hex()
        + "'"
    )


def cases(captures):
    controls = {
        "small": ((-61.1, 31, -61, 31.1), 256, 4326, 4),
        "large": ((-61.1, 1.1, -31.1, 31.1), 256, 4326, 4),
        "native_seam": ((-65.25, 25.55, -64.35, 26.45), 18, 4326, 4),
        "off_grid": ((-61.073, 26.123, -56.073, 31.123), 167, 4326, 4),
        "padded_north": ((-61, 89, -59, 91), 80, 4326, 4),
        "padded_world_corner": ((-181, 89, -179, 91), 80, 4326, 4),
        "projected": ((-61.1, 26.1, -56.1, 31.1), 256, 3857, 4),
        "band_seam": ((3, -2, 13, 7), 10, 4326, 91),
        "fractional_band_seam": ((3.1, -2.6, 12.2, 6.8), 37, 4326, 91),
        "mixed_nodata_padding": ((-3, -6, 11, 5), 28, 4326, 91),
        "skewed_seam": ((2, -3, 14, 6), 32, 4326, 92),
        "skewed_bilinear": ((2, -3, 14, 6), 32, 4326, 92),
        "skewed_cubic": ((2, -3, 14, 6), 32, 4326, 92),
    }
    output = {
        k: captures[prod]["parameters"]
        for k, prod in (("native256", "wcs/native256"), ("hd512", "cog-export/hd512"))
    }
    for name, (bounds, size, srid, rid) in controls.items():
        output[name] = [
            rectangle(bounds),
            "4326",
            "1",
            str(rid),
            str(srid),
            str(size),
            str(size),
        ]
    return output


def signature(q):
    q = once(
        q,
        "ST_AsGDALRaster(rast, 'GTiff') AS data,",
        "rast AS upstream, ST_AsGDALRaster(rast, 'GTiff') AS data,",
    )
    return f"""WITH payload AS MATERIALIZED ({q}),
    decoded AS MATERIALIZED (SELECT ST_FromGDALRaster(data) AS r FROM payload)
    SELECT COALESCE((SELECT row_to_json(s) FROM (SELECT encode(sha256(data),'hex') AS sha256,
      octet_length(data) AS bytes,{COLS},
      ST_MetaData(r) AS decoded_grid, ARRAY(SELECT json_build_object(
        'type',ST_BandPixelType(r,i),'nodata',ST_BandNoDataValue(r,i),'valid',ST_Count(r,i,true),
        'valid_zero',ST_ValueCount(r,i,true,0::float8),'sample_sum',(ST_SummaryStats(r,i,true)).sum,
        'sample_mask_sha256',encode(sha256(array_send(ST_DumpValues(r,i,true))),'hex'),
        'upstream_nodata',ST_BandNoDataValue(upstream,i),
        'upstream_sample_mask_sha256',encode(sha256(array_send(ST_DumpValues(upstream,i,true))),'hex'))
        FROM generate_series(1,ST_NumBands(r)) i) AS bands FROM payload,decoded) s),'null'::json)"""


def script(capture, params):
    q = capture["wcs/native256"]["query"]
    if any(item["query"] != q for item in capture.values()):
        raise ValueError("Captured public statements do not match")
    rows = [
        "BEGIN;",
        "SET LOCAL statement_timeout='20s';",
        "SET LOCAL plan_cache_mode='force_custom_plan';",
        SYNTHETIC,
    ]

    def evidence(tag, command):
        rows.extend([f"\\echo @@{tag}", command + ";"])

    evidence(
        "env",
        """SELECT json_build_object('postgres',version(),'postgis',postgis_full_version(),
      'jit', current_setting('jit'),'plan_cache_mode',current_setting('plan_cache_mode'),
      'registration', (SELECT description FROM honua.raster_data WHERE id=4),
      'blocks', (SELECT count(*) FROM honua.raster_blocks WHERE raster_data_id=4 AND overview_factor=1),
      'synthetic', (SELECT json_agg(t) FROM (SELECT id,ST_NumBands(raster) AS bands,
      ST_Count(raster,1,true) AS band1_valid, ST_Count(raster,2,true) AS band2_valid,
      ST_ValueCount(raster,2,true,0::float8) AS band2_valid_zero FROM clip_data ORDER BY id) t))""",
    )
    prepared = set()
    for name, binds in params.items():
        synthetic = binds[3] in ("91", "92")
        kernel = {"skewed_bilinear": "Bilinear", "skewed_cubic": "Cubic"}.get(
            name, "NearestNeighbor"
        )
        ctx = ("synthetic_" if synthetic else "native_") + kernel.lower()
        if ctx not in prepared:
            base = q.replace("'NearestNeighbor'", f"'{kernel}'")
            if synthetic:
                base = base.replace('"honua".raster_data', "pg_temp.clip_data").replace(
                    '"honua".raster_blocks', "pg_temp.clip_blocks"
                )
            for arm, query in queries(base).items():
                for prefix, select in (("run", query), ("sig", signature(query))):
                    rows.append(
                        f"PREPARE {prefix}_{ctx}_{arm}({WCS_PARAMETER_TYPES}) AS {select};"
                    )
            prepared.add(ctx)
        args = ", ".join(binds)
        for arm in ARMS:
            if name.startswith("skewed") and arm == "preclip":
                rows.extend(
                    [
                        "SAVEPOINT skewed_oracle;",
                        "SET LOCAL statement_timeout='3s';",
                        r"\set ON_ERROR_STOP off",
                    ]
                )
                evidence(f"sig/{name}/{arm}", f"EXECUTE sig_{ctx}_{arm}({args})")
                rows.extend(
                    [
                        r"\if :ERROR",
                        r"\set failure :SQLSTATE",
                        "ROLLBACK TO SAVEPOINT skewed_oracle;",
                        "SELECT json_build_object('error_sqlstate', :'failure');",
                        r"\endif",
                        r"\set ON_ERROR_STOP on",
                        "RELEASE SAVEPOINT skewed_oracle;",
                        "SET LOCAL statement_timeout='20s';",
                    ]
                )
            else:
                evidence(f"sig/{name}/{arm}", f"EXECUTE sig_{ctx}_{arm}({args})")
        if name not in ("native256", "small", "large", "hd512"):
            continue
        for rep in range(-1, 12):
            rotated = ARMS[rep % 3 :] + ARMS[: rep % 3]
            for pos, arm in enumerate(rotated if rep % 6 < 3 else rotated[::-1]):
                evidence(
                    f"plan/{name}/{rep}/{pos}/{arm}",
                    f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) EXECUTE run_{ctx}_{arm}({args})",
                )
    rows.append("ROLLBACK;")
    return "\n".join(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    capture = json.loads(gzip.decompress(PREVIOUS.read_bytes()))
    params = cases(capture)
    start = datetime.now(UTC).isoformat()
    started = time.monotonic()
    raw = sql(args.db, script(capture, params))
    end = datetime.now(UTC).isoformat()
    elapsed = time.monotonic() - started
    parts = re.split(r"^@@(.+)$", raw, flags=re.MULTILINE)
    entries = {
        key: json.loads(value)
        for key, value in zip(parts[1::2], parts[2::2], strict=True)
    }
    if (
        not entries["env"]["registration"].endswith(
            capture["wcs/native256"]["source_sha256"]
        )
        or entries["env"]["blocks"] != 435
    ):
        raise ValueError("Unexpected live source")
    synthetic = entries["env"]["synthetic"]
    if [grid["id"] for grid in synthetic] != [91, 92] or any(
        grid["bands"] != 2
        or grid["band1_valid"] != 191
        or grid["band2_valid"] != 192
        or grid["band2_valid_zero"] <= 0
        for grid in synthetic
    ):
        raise ValueError(
            "Synthetic source lacks intended NoData and valid zero controls"
        )
    for name, prod in (("native256", "wcs/native256"), ("hd512", "cog-export/hd512")):
        if entries[f"sig/{name}/current"]["sha256"] != capture[prod]["http_sha256"]:
            raise ValueError(f"{name} differs from public TIFF")
    result = {
        "env": entries["env"],
        "sql_started_utc": start,
        "sql_finished_utc": end,
        "sql_wall_seconds": elapsed,
        "public_sql_gzip_sha256": hashlib.sha256(PREVIOUS.read_bytes()).hexdigest(),
        "oracles": {},
        "timings": {},
    }
    for name in params:
        signatures = {arm: entries[f"sig/{name}/{arm}"] for arm in ARMS}
        current = signatures["current"]
        if not current or not current["bytes"] or not current["bands"]:
            raise ValueError(f"{name} has incomplete control output")
        result["oracles"][name] = {
            "identical": len(
                {json.dumps(sig, sort_keys=True) for sig in signatures.values()}
            )
            == 1,
            "signatures": signatures,
        }
    for name in ("native256", "small", "large", "hd512"):
        reps = {}
        for key, record in entries.items():
            if key.startswith("plan/" + name + "/"):
                _, _, r, _, arm = key.split("/")
                if record[0]["Plan"]["Actual Rows"] != 1:
                    raise ValueError(f"Unqualified row in {key}")
                if int(r) >= 0:
                    reps.setdefault(int(r), {})[arm] = record[0]["Execution Time"]
        if len(reps) != 12 or any(set(row) != set(ARMS) for row in reps.values()):
            raise ValueError(f"Incomplete measurements for {name}")
        result["timings"][name] = {
            "median_ms": {arm: median(r[arm] for r in reps.values()) for arm in ARMS},
            "range_ms": {
                arm: [
                    min(r[arm] for r in reps.values()),
                    max(r[arm] for r in reps.values()),
                ]
                for arm in ARMS
            },
            "preclip_minus_current_paired_median_ms": median(
                r["preclip"] - r["current"] for r in reps.values()
            ),
            "preclip_faster_pairs": sum(
                r["preclip"] < r["current"] for r in reps.values()
            ),
            "preclip_minus_halo_once_paired_median_ms": median(
                r["preclip"] - r["halo_once"] for r in reps.values()
            ),
            "preclip_faster_than_halo_once_pairs": sum(
                r["preclip"] < r["halo_once"] for r in reps.values()
            ),
        }
    args.output.mkdir(parents=True, exist_ok=True)
    artifact = {
        "binds": params,
        "query_variants": queries(capture["wcs/native256"]["query"]),
        "entries": entries,
    }
    (args.output / "plans.json.gz").write_bytes(
        gzip.compress(json.dumps(artifact, separators=(",", ":")).encode(), mtime=0)
    )
    (args.output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    print(
        json.dumps(
            {
                "timings": result["timings"],
                "failed_oracles": [
                    k for k, v in result["oracles"].items() if not v["identical"]
                ],
            }
        )
    )


if __name__ == "__main__":
    main()
