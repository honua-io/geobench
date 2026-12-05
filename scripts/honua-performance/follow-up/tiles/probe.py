#!/usr/bin/env python3
"""Emit a SQL-only comparison for the mapped z14 WebMercatorQuad line and polygon fixtures."""
import argparse
import os
from itertools import permutations

SHAPE = os.environ.get("TILE_PROBE_SHAPE", "line")
TABLE = {"line": "tile_lines", "polygon": "tile_polygons"}[SHAPE]
ENVELOPE = "ST_TileEnvelope(14,8192,8192)"
WIDTH = f"(ST_XMax({ENVELOPE})-ST_XMin({ENVELOPE}))"
FILTER_ENV = f"ST_Transform(ST_Expand({ENVELOPE}, {WIDTH}*256/4096),4326)"
LAT = "85.0511287798066"
SCALES = [0, 0, 4, 8, 16, 32, 64]
FIRST_SHARED_STEP = {"current": 7, "share_all": 0, "share_retries": 1, "share_geometry_retries": 2}
ARMS = (["current", "share_geometry_retries"] if os.environ.get("TILE_PROBE_MODE") == "geometry" else
        ["current", "share_all", "share_retries"])
# Fixed before measuring. strip_only's budget is replaced by the midpoint of
# the separately validated full and stripped sizes, to select exactly pass 1.
CASES = {"full": 20_000_000, "dense": 512_000, "strip_only": None}
ATTRS = "jsonb_build_object('id'::text,id,'label'::text,label) AS attributes"


def finite(g):
    return f"""COALESCE((ST_3DPerimeter({g}) + ST_3DLength({g})
        + ST_XMin({g}) + ST_XMax({g}) + ST_YMin({g}) + ST_YMax({g})
        + ST_ZMin({g}) + ST_ZMax({g}) + CASE ST_GeometryType({g})
        WHEN 'ST_Point' THEN ST_X({g}) + ST_Y({g}) + COALESCE(ST_Z({g}),0) + COALESCE(ST_M({g}),0)
        WHEN 'ST_MultiPoint' THEN ST_X(ST_Centroid({g})) + ST_Y(ST_Centroid({g}))
        ELSE 0 END) * 0, 0) = 0"""


def clamp_point(p):
    x = f"ST_X({p})"
    y = f"LEAST(GREATEST(ST_Y({p}),-{LAT}),{LAT})"
    points = [f"ST_MakePoint({x},{y})", f"ST_MakePointM({x},{y},ST_M({p}))",
              f"ST_MakePoint({x},{y},ST_Z({p}))",
              f"ST_MakePoint({x},{y},ST_Z({p}),ST_M({p}))"]
    branches = " ".join(f"WHEN {i} THEN ST_SetSRID({v},4326)" for i, v in enumerate(points[:3]))
    return f"CASE ST_Zmflag({p}) {branches} ELSE ST_SetSRID({points[3]},4326) END"


def projected(g):
    p = f"CASE WHEN {finite(g)} THEN {g} END"
    return f"""ST_Transform(CASE ST_GeometryType({p}) WHEN 'ST_Point' THEN {clamp_point(p)}
        WHEN 'ST_MultiPoint' THEN (SELECT ST_Multi(ST_Collect({clamp_point('pt.geom')}))
            FROM ST_Dump({p}) AS pt)
        ELSE ST_ClipByBox2D({p},ST_MakeEnvelope(-180,-{LAT},180,{LAT},4326)) END,3857)"""


def clip(g):
    return f"ST_AsMVTGeom({g},{ENVELOPE},4096,256)"


def encode(step, projected_geometry, original_clip):
    if step < 2:
        return original_clip
    tolerance = f"{WIDTH}/4096*{SCALES[step]}"
    simplified = clip(f"ST_SimplifyPreserveTopology({projected_geometry},{tolerance})")
    return f"CASE WHEN {original_clip} IS NULL THEN NULL ELSE COALESCE({simplified},{original_clip}) END"


def select_source(columns):
    return f"""SELECT {columns} FROM {TABLE} WHERE geom::geometry && {FILTER_ENV}
        AND ST_Intersects(geom::geometry,{FILTER_ENV}) AND {finite('geom::geometry')}
        ORDER BY id LIMIT 50000"""


def aggregate(rows):
    return f"SELECT ST_AsMVT(tile,'layer',4096,'geom') FROM ({rows}) AS tile"


def current_pass(i):
    g = projected("geom::geometry")
    columns = ["id::bigint AS objectid"]
    if i == 0:
        columns.append(ATTRS)
    columns.append(encode(i, g, clip(g)) + " AS geom")
    return aggregate(select_source(", ".join(columns)))


def stages(first):
    # Materialize after limit/ordering, retain exactly the source ordinals.
    # The two fences force transform and original visibility to be evaluated once.
    source = select_source("id, " + ("label, " if first == 0 else "") + projected("geom::geometry") + " AS target_geom")
    return [f"projected AS MATERIALIZED ({source})",
            f"ready AS MATERIALIZED (SELECT *, {clip('target_geom')} AS original_clip FROM projected)"]


def shared_pass(i):
    columns = ["id::bigint AS objectid"]
    if i == 0:
        columns.append(ATTRS)
    columns.append(encode(i, "target_geom", "original_clip") + " AS geom")
    return aggregate("SELECT " + ", ".join(columns) + " FROM ready ORDER BY id")


def shared_statement(first):
    ctes = stages(first)
    for i in range(first, 7):
        ctes.append(f"p{i}(b) AS MATERIALIZED ({shared_pass(i)})")
    result = "ROW(-1,NULL)::tile_result"
    for i in reversed(range(first, 7)):
        b = f"(SELECT p{i}.b FROM p{i})"
        result = f"CASE WHEN octet_length({b}) BETWEEN 1 AND budget THEN ROW({i},{b})::tile_result ELSE {result} END"
        if i == 0:
            result = f"CASE WHEN COALESCE(octet_length({b}),0)=0 THEN ROW(0,NULL)::tile_result ELSE {result} END"
    return "WITH " + ",\n".join(ctes) + "\nSELECT " + result


def create_arm(arm):
    statements = []
    n = FIRST_SHARED_STEP[arm]
    for i in range(n):
        statements.append(f"b := ({current_pass(i)});")
        if i == 0:
            statements.append("IF COALESCE(octet_length(b),0)=0 THEN RETURN ROW(0,NULL)::tile_result; END IF;")
        statements.append(f"IF octet_length(b) BETWEEN 1 AND budget THEN RETURN ROW({i},b)::tile_result; END IF;")
    if n < 7:
        statements.append(f"RETURN ({shared_statement(n)});")
    else:
        statements.append("RETURN ROW(-1,NULL)::tile_result;")
    body = "\n".join(statements)
    return f"CREATE FUNCTION {arm}(budget int) RETURNS tile_result LANGUAGE plpgsql AS $$ DECLARE b bytea; BEGIN {body} END $$;"


def setup():
    print("CREATE TYPE tile_result AS (step int, tile bytea);")
    for arm in ARMS:
        print(create_arm(arm))
    print("CREATE TABLE hashes(arm text,step int,bytes int,sha256 text,PRIMARY KEY(arm, step));")
    for arm in ("current", "shared"):
        for i in range(7):
            query = current_pass(i) if arm == "current" else "WITH " + ", ".join(stages(0)) + " " + shared_pass(i)
            print(f"INSERT INTO hashes SELECT '{arm}',{i},octet_length(b),encode(sha256(b),'hex') FROM ({query}) AS t(b);")
    print("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM hashes a JOIN hashes b USING(step) WHERE a.arm='current' AND b.arm='shared'
            AND (a.bytes,a.sha256) IS DISTINCT FROM (b.bytes,b.sha256)) THEN RAISE EXCEPTION 'pass mismatch'; END IF;
        IF to_regclass('tile_lines') IS NOT NULL AND (NOT EXISTS (SELECT 1 FROM hashes WHERE arm='current' AND step=0 AND bytes=704718 AND
            sha256='38b86e117ed3db8709e121c3fc992c2770bb97a27ce3f9851c292de2948c4373') OR
           NOT EXISTS (SELECT 1 FROM
            (SELECT bytes,sha256 FROM hashes WHERE arm='current' AND bytes BETWEEN 1 AND 512000 ORDER BY step LIMIT 1) tight
            WHERE bytes=24771 AND sha256='e83508c6188995536256ddc24bd66f24bbab48c64901d7a64571c07f080ad607'))
            THEN RAISE EXCEPTION 'historical HTTP golden mismatch %',
                (SELECT json_agg(h) FROM hashes h WHERE arm='current'); END IF;
        END $$;""")
    print("CREATE TABLE cases(name text PRIMARY KEY, budget int);")
    for name, value in CASES.items():
        budget = value or "(SELECT (MAX(bytes)+MIN(bytes))/2 FROM hashes WHERE arm='current' AND step IN(0,1))"
        print(f"INSERT INTO cases VALUES('{name}',{budget});")
    print("""CREATE TABLE results(block int, position int, name text, arm text, budget int, step int, bytes int, sha256 text, ms numeric);
        CREATE PROCEDURE sample(n int, pos int, scenario text, strategy text) LANGUAGE plpgsql AS $$
        DECLARE b int; r tile_result; t timestamptz; dt interval; expected hashes%rowtype;
        BEGIN SELECT budget INTO STRICT b FROM cases WHERE name=scenario;
            t := clock_timestamp();
            CASE strategy WHEN 'current' THEN r:=current(b); WHEN 'share_all' THEN r:=share_all(b);
                WHEN 'share_retries' THEN r:=share_retries(b);
                WHEN 'share_geometry_retries' THEN r:=share_geometry_retries(b);
                ELSE RAISE EXCEPTION 'unknown arm'; END CASE;
            dt := clock_timestamp()-t;
            SELECT * INTO STRICT expected FROM hashes WHERE arm='current' AND bytes BETWEEN 1 AND b ORDER BY step LIMIT 1;
            IF (r.step,octet_length(r.tile),encode(sha256(r.tile),'hex')) IS DISTINCT FROM
                (expected.step,expected.bytes,expected.sha256) THEN RAISE EXCEPTION 'sample mismatch %/%',scenario,strategy; END IF;
            INSERT INTO results VALUES(n,pos,scenario,strategy,b,r.step,expected.bytes,expected.sha256,extract(epoch FROM dt)*1000);
        END $$;""")


def small_control():
    # Same spatial, SQL, and budget configuration but only 100 rows.
    print(f"DELETE FROM {TABLE} WHERE id>100; ANALYZE {TABLE}; TRUNCATE results,hashes,cases;")
    print("INSERT INTO cases VALUES ('small_full',512000);")
    print("INSERT INTO hashes SELECT 'current',0,octet_length(b),encode(sha256(b),'hex') FROM ("
          + current_pass(0) + ") t(b);")
    orders = list(permutations(ARMS))
    for block in range(7):
        for pos, arm in enumerate(orders[(block-1) % len(orders)], 1):
            print(f"CALL sample({block},{pos},'small_full','{arm}');")


def measurements():
    cases = list(CASES)
    orders = list(permutations(ARMS))
    for block in range(7):
        for j in range(len(cases)):
            case = cases[(j + block) % len(cases)]
            order = orders[(block-1 + cases.index(case)) % len(orders)]
            for pos, arm in enumerate(order, 1):
                print(f"CALL sample({block},{pos},'{case}','{arm}');")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["setup", "measure", "small"])
    args = parser.parse_args()
    if args.action == "setup":
        setup()
    elif args.action == "small":
        small_control()
    else:
        measurements()
