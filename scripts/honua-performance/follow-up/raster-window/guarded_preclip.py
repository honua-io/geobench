#!/usr/bin/env python3
"""Check a guarded native preclip against the complete captured nearest export row."""

import argparse
import gzip
import json
import re
import runpy
from datetime import UTC, datetime
from pathlib import Path

from experiment import WCS_PARAMETER_TYPES, sql

prior = runpy.run_path(str(Path(__file__).with_name("preclip-blocks.py")))
# Check the actual block's header and the original declared band metadata.
GUARD = """ST_ScaleX(b.rast) > 0 AND ST_ScaleY(b.rast) < 0
             AND ST_SkewX(b.rast) = 0 AND ST_SkewY(b.rast) = 0
             AND ST_NumBands(b.rast) = 1 AND cardinality(b.band_nodata) = 1 AND b.band_nodata[1] IS NOT NULL
             AND ST_BandPixelType(b.rast,1) IN ('8BUI','8BSI','16BUI','16BSI','32BUI','32BSI')
             AND ST_BandNoDataValue(b.rast,1) = b.band_nodata[1]"""
# Row 5 is skewed; row 2 has no declared NoData; row 3 is entirely NoData.
# Include two non-square, decimal-resolution coverages away from the origin.
FIXTURE = """
CREATE TEMP TABLE clip_data ON COMMIT DROP AS
SELECT id,layer_id,raster FROM honua.raster_data WITH NO DATA;
CREATE TEMP TABLE clip_blocks ON COMMIT DROP AS
SELECT raster_data_id,overview_factor,rast,extent,band_nodata FROM honua.raster_blocks WITH NO DATA;
INSERT INTO clip_data SELECT id,1,
CASE WHEN id=3 THEN r ELSE ST_SetValues(r,1,1,1,pixels) END FROM (
SELECT id, ST_AddBand(ST_MakeEmptyRaster(24,17,ox,oy,sx,sy,kx,ky,4326),'16BSI'::text,
  coalesce(nd,0)::double precision,nd::double precision) AS r,
ARRAY(SELECT ARRAY(SELECT (CASE WHEN x=12 AND y=7 THEN coalesce(nd,0)
    ELSE (x+3*y)%7 END)::float8 FROM generate_series(1,24) x) FROM generate_series(1,17) y) AS pixels
FROM (VALUES (1,0,8,1,-1,0,0,-32768),(2,0,8,1,-1,0,0,NULL),(3,0,8,1,-1,0,0,-32768),
(4,0,8,1,-1,0,0,0),(5,0,8,1,-1,0.25,0.125,-32768),
(6,-129.9,48.2,0.1,-0.07,0,0,-32768),(7,-129.9,48.2,0.2,-0.07,0,0,-32768))
AS grid(id,ox,oy,sx,sy,kx,ky,nd)) g;
INSERT INTO clip_data SELECT 8,1,ST_AddBand(raster,'16BSI'::text,0,NULL::float8)
FROM clip_data WHERE id=1;
INSERT INTO clip_data SELECT 9,1,raster FROM clip_data WHERE id=1;
INSERT INTO clip_blocks SELECT id,1,b, ST_SetSRID(ST_Envelope(b),0),ARRAY[ST_BandNoDataValue(raster,1)]
FROM clip_data CROSS JOIN LATERAL ST_Tile(raster,8,8) b;
UPDATE clip_blocks SET band_nodata=ARRAY[NULL::float8]
WHERE raster_data_id=9 AND ST_UpperLeftX(rast) = 8;
ANALYZE clip_blocks;
ANALYZE clip_data;
"""


def query_variant(q):
    q = prior["once"](
        prior["once"](q, prior["LEVEL"], prior["ONCE"]),
        prior["HALO"],
        "window_level.halo",
    )
    return prior["once"](
        q,
        "ST_Union(b.rast)",
        f"""ST_Union(CASE WHEN {GUARD}
             THEN ST_Clip(b.rast,window_level.halo,TRUE) ELSE b.rast END)""",
    )


def cases(capture):
    result = {
        k: (False, v["parameters"])
        for k, v in capture.items()
        if k in ("wcs/native256", "cog-export/hd512")
    }

    def add(name, grid, bounds, size):
        result[name] = (
            True,
            [
                prior["rectangle"](bounds),
                "4326",
                "1",
                str(grid),
                "4326",
                str(size),
                str(size),
            ],
        )

    for name, grid in (
        ("valid_zero", 1),
        ("unset_nodata", 2),
        ("all_nodata", 3),
        ("explicit_zero_nodata", 4),
        ("skewed", 5),
        ("multiband_stale_array", 8),
        ("mixed_guard_seam", 9),
    ):
        add(name, grid, (4, -5, 19, 6), 37)
    for name, bounds in (
        ("fully_outside", (40, 0, 48, 8)),
        ("outside_within_halo", (25.25, 0, 27.25, 8)),
        ("outside_at_halo", (26, 0, 28, 8)),
        ("touch_east", (24, 0, 32, 8)),
        ("touch_south", (4, -17, 12, -9)),
        ("touch_corner", (24, -17, 32, -9)),
        ("partial_edge", (21, -11, 26, -7)),
        ("seam", (7.5, -0.5, 8.5, 0.5)),
    ):
        add(name, 1, bounds, 32)
    # Exact and half-cell source edges, both square and non-square pixels, across block seams.
    for grid, dx in ((6, 0.1), (7, 0.2)):
        for offset in (0, 0.5):
            for n in (2, 7, 8, 13):
                bounds = (
                    -129.9 + (7 + offset) * dx,
                    48.2 - (3 + offset + n) * 0.07,
                    -129.9 + (7 + offset + n) * dx,
                    48.2 - (3 + offset) * 0.07,
                )
                for size in (8, 21):
                    add(f"decimal_{grid}_{offset:g}_{n}_{size}", grid, bounds, size)
    return result


def statements(capture, requests):
    original = capture["cog-export/native256"]["query"]
    if any(item["query"] != original for item in capture.values()):
        raise ValueError("The recorded public endpoints use different SQL")
    if any(
        capture["wcs/native256"][field] != capture["cog-export/native256"][field]
        for field in ("parameters", "http_bytes", "http_sha256")
    ):
        raise ValueError(
            "The native256 control differs from the captured ImageServer export"
        )
    lines = [
        "BEGIN;",
        "SET LOCAL statement_timeout='5s';",
        "SET LOCAL plan_cache_mode='force_custom_plan';",
        FIXTURE,
    ]
    lines.extend(
        [
            "\\echo @@fixtures",
            f"""SELECT json_agg(s ORDER BY id) FROM (SELECT id,ST_SkewX(raster) AS skew_x,ST_NumBands(raster) AS bands,
        ST_BandNoDataValue(raster,1) AS nodata,ST_Count(raster,1,true) AS valid,
        ST_ValueCount(raster,1,true,0::float8) AS valid_zero,
        (SELECT count(*) FROM clip_blocks b WHERE b.raster_data_id=id AND {GUARD}) AS eligible_blocks
        FROM clip_data) s;""",
        ]
    )
    for form in ("real", "fixture"):
        q = original
        if form == "fixture":
            q = q.replace('"honua".raster_data', "pg_temp.clip_data").replace(
                '"honua".raster_blocks', "pg_temp.clip_blocks"
            )
        for arm, selected in (("baseline", q), ("candidate", query_variant(q))):
            lines.append(
                f"PREPARE sig_{form}_{arm}({WCS_PARAMETER_TYPES}) AS {prior['signature'](selected)};"
            )
    for name, (fixture, binds) in requests.items():
        for arm in ("baseline", "candidate"):
            lines.extend(
                [
                    "SAVEPOINT before_probe;",
                    r"\set ON_ERROR_STOP off",
                    f"\\echo @@{name}:{arm}",
                    f"EXECUTE sig_{'fixture' if fixture else 'real'}_{arm}({','.join(binds)});",
                    r"\if :ERROR",
                    r"\set failure :SQLSTATE",
                    "ROLLBACK TO SAVEPOINT before_probe;",
                    "SELECT json_build_object('error_sqlstate', :'failure');",
                    r"\endif",
                    r"\set ON_ERROR_STOP on",
                    "RELEASE SAVEPOINT before_probe;",
                ]
            )
    lines.append("ROLLBACK;")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    capture = json.loads(gzip.decompress(prior["PREVIOUS"].read_bytes()))
    requests = cases(capture)
    start = datetime.now(UTC).isoformat()
    raw = sql(args.db, statements(capture, requests))
    parts = re.split(r"^@@(.+)$", raw, flags=re.MULTILINE)
    rows = {k: json.loads(v) for k, v in zip(parts[1::2], parts[2::2], strict=True)}
    fixtures = rows.pop("fixtures")
    if any((r["eligible_blocks"] > 0) != (r["id"] not in (2, 5, 8)) for r in fixtures):
        raise ValueError("unexpected candidate guard result")
    if not any(r["id"] == 9 and r["eligible_blocks"] == 6 for r in fixtures):
        raise ValueError(
            "mixed seam fixture requires both eligible and fallback blocks"
        )
    results = {
        k: {
            "baseline": rows[k + ":baseline"],
            "candidate": rows[k + ":candidate"],
            "identical": rows[k + ":baseline"] == rows[k + ":candidate"],
        }
        for k in requests
    }
    for product in ("wcs/native256", "cog-export/hd512"):
        if results[product]["baseline"]["sha256"] != capture[product]["http_sha256"]:
            raise ValueError("captured product does not match cumulative public TIFF")
    mismatched = [k for k, v in results.items() if not v["identical"]]
    null_allowed = {
        "fully_outside",
        "outside_within_halo",
        "outside_at_halo",
        "touch_east",
        "touch_south",
        "touch_corner",
    }
    invalid = []
    for case, pair in results.items():
        for arm in ("baseline", "candidate"):
            row = pair[arm]
            if row is None and case in null_allowed:
                continue
            if (
                not row
                or not row.get("sha256")
                or not row.get("bands")
                or row["bytes"] <= 0
            ):
                invalid.append(f"{case}:{arm}")
    output = {
        "started_utc": start,
        "finished_utc": datetime.now(UTC).isoformat(),
        "server_base": "e13ab22dfe821bf6a01a80961cd8fbd249e09e7e",
        "fixtures": fixtures,
        "mismatched": mismatched,
        "invalid": invalid,
        "oracles": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2) + "\n")
    print(
        json.dumps(
            {
                "pairs": len(results),
                "mismatched": mismatched,
                "invalid": invalid,
                "fixtures": fixtures,
            }
        )
    )

    return bool(mismatched or invalid)


if __name__ == "__main__":
    raise SystemExit(main())
