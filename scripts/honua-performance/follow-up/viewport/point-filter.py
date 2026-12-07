#!/usr/bin/env python3
"""Replay the captured rectangle page and exact count with two point predicates."""

import csv
import hashlib
import json
import math
import random
import runpy
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOXES = {
    "small": (139.565, 35.565, 139.815, 35.815),
    "medium": (137.19, 33.19, 142.19, 38.19),
    "world": (-180.0, -90.0, 180.0, 90.0),
    "empty": (0.0, 89.0, 1.0, 89.9),
}
PROPERTIES = (
    "temperature",
    "created_at",
    "updated_at",
    "id",
    "feature_name",
    "category",
    "status",
    "priority",
    "population",
    "country_code",
    "description",
)
STAGES = ("page", "count")
PREDICATES = ("intersects", "xy")
MODES = ("custom", "generic")
REPEATS = 9


def filters(lo_x, lo_y, hi_x, hi_y):
    geom = '"geom"::geometry'
    envelope = f"ST_MakeEnvelope({lo_x}, {lo_y}, {hi_x}, {hi_y}, 4326)"
    broad = f"{geom} && {envelope}"
    return {
        "intersects": f"ST_Intersects({geom}, {envelope})",
        "xy": f"({broad} AND ST_X({geom}) BETWEEN {lo_x} AND {hi_x} "
        f"AND ST_Y({geom}) BETWEEN {lo_y} AND {hi_y})",
        "broad": broad,
    }


def controls():
    """Probe the corners and both representable neighbors of each edge."""
    x1, y1, x2, y2 = BOXES["small"]
    xm, ym = (x1 + x2) / 2, (y1 + y2) / 2
    points = [(x, y) for x in (x1, xm, x2) for y in (y1, ym, y2)]
    for direction in [-math.inf, math.inf]:
        points.extend((math.nextafter(x, direction), ym) for x in (x1, x2))
        points.extend((xm, math.nextafter(y, direction)) for y in (y1, y2))
    values = [
        f"({i}, ST_SetSRID(ST_Point({x!r}::float8,{y!r}::float8),4326), "
        f"{str(x1 <= x <= x2 and y1 <= y <= y2).upper()})"
        for i, (x, y) in enumerate(points)
    ]
    values.extend(
        [
            "(100, NULL::geometry, FALSE)",
            "(101, 'SRID=4326;POINT EMPTY'::geometry, FALSE)",
        ]
    )
    f = filters(*BOXES["small"])
    return (
        "WITH c(id, geom, expected) AS (VALUES " + ", ".join(values) + ") "
        "SELECT jsonb_build_object('controls', count(*), "
        f"'intersects_errors', count(*) FILTER (WHERE ({f['intersects']} IS TRUE) <> expected), "
        f"'xy_errors', count(*) FILTER (WHERE ({f['xy']} IS TRUE) <> expected), "
        f"'broad_false_positives', count(*) FILTER (WHERE ({f['broad']}) AND NOT expected)) FROM c;"
    )


def guarded_count(table, column, srid, predicates):
    # The database locks the referenced relation for this statement. CASE executes
    # one aggregate, allowing PostgreSQL to plan each spatial predicate separately.
    guard = f"""EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
        WHERE a.attrelid = pg_catalog.to_regclass('{table}') AND a.attname = '{column}'
          AND NOT a.attisdropped AND c.relkind IN ('r','p')
          AND a.atttypid = 'geometry'::regtype AND a.atttypmod >= 0
          AND pg_catalog.format_type(a.atttypid,a.atttypmod) = 'geometry(Point,{srid})'
    )"""
    return f"""SELECT CASE WHEN {guard}
        THEN (SELECT COUNT(*)::bigint FROM {table} WHERE {predicates["xy"]})
        ELSE (SELECT COUNT(*)::bigint FROM {table} WHERE {predicates["intersects"]})
        END AS count"""


def guarded_controls():
    predicates = filters(*BOXES["small"])
    # A crossing line intersects the box even with both endpoints outside it.
    # A polygon whose hole contains the box overlaps its float envelope only.
    mixed = """(1, 'SRID=4326;POINT(139.7 35.7)'),
        (2, 'SRID=4326;LINESTRING(138 35.7,141 35.7)'),
        (3, 'SRID=4326;POLYGON((138 34,141 34,141 37,138 37,138 34),
                                (139 35,139 36,140 36,140 35,139 35))'),
        (4, NULL), (5, 'SRID=4326;POINT EMPTY')"""
    return f"""
CREATE TEMP TABLE generic_control (id int, geom geometry);
INSERT INTO generic_control VALUES {mixed};
CREATE TEMP VIEW view_control AS SELECT * FROM generic_control;
CREATE TEMP TABLE z_control (geom geometry(PointZ,4326));
INSERT INTO z_control VALUES ('SRID=4326;POINT Z(139.7 35.7 9)');
CREATE TEMP TABLE typed_control (geom geometry(Point,4326));
INSERT INTO typed_control VALUES ('SRID=4326;POINT(139.7 35.7)'), (NULL), ('SRID=4326;POINT EMPTY');
CREATE TEMP TABLE drift_control (geom geometry(Point,4326));
INSERT INTO drift_control VALUES ('SRID=4326;POINT(139.7 35.7)');
PREPARE drift_probe AS {guarded_count("pg_temp.drift_control", "geom", 4326, predicates)};
DO $$ DECLARE n bigint; BEGIN
    EXECUTE 'EXECUTE drift_probe' INTO n;
    IF n <> 1 THEN RAISE EXCEPTION 'typed count was %', n; END IF;
END $$;
ALTER TABLE drift_control ALTER COLUMN geom TYPE geometry;
INSERT INTO drift_control VALUES ('SRID=4326;LINESTRING(138 35.7,141 35.7)');
DO $$ DECLARE n bigint; BEGIN
    EXECUTE 'EXECUTE drift_probe' INTO n;
    IF n <> 2 THEN RAISE EXCEPTION 'altered count was %', n; END IF;
END $$;
SELECT jsonb_build_object(
    'generic', ({guarded_count("pg_temp.generic_control", "geom", 4326, predicates)}),
    'view', ({guarded_count("pg_temp.view_control", "geom", 4326, predicates)}),
    'point_z', ({guarded_count("pg_temp.z_control", "geom", 4326, predicates)}),
    'point', ({guarded_count("pg_temp.typed_control", "geom", 4326, predicates)}));
"""


def generate(path, guarded=False):
    stages = ("count",) if guarded else STAGES
    captured = (HERE / "ogc-page.sql").read_text().split("\n", 1)[1].strip()
    with path.open("w") as sql:

        def emit(statement):
            print(statement, file=sql)

        emit(controls())
        if guarded:
            emit(guarded_controls())
        emit("""SET max_parallel_workers_per_gather=0;
CREATE FUNCTION pg_temp.sample(stmt text, args text, rep int, mode text, city text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE doc jsonb; rec record; ids jsonb := '[]'; digest text := '';
BEGIN
    PERFORM set_config('plan_cache_mode', 'force_' || mode || '_plan', true);
    IF rep = -2 THEN
        FOR rec IN EXECUTE format('EXECUTE %I(%s)',stmt,args) LOOP
            ids := ids || CASE WHEN stmt LIKE 'page_%' THEN to_jsonb(rec)->'objectid'
                               ELSE to_jsonb(rec)->'count' END;
            digest := digest || md5(to_jsonb(rec)::text);
        END LOOP;
        doc := jsonb_build_object('values',ids,'rows_digest',md5(digest));
    ELSE
        EXECUTE format('EXPLAIN (ANALYZE, BUFFERS, SERIALIZE TEXT, TIMING OFF, FORMAT JSON) EXECUTE %I(%s)',stmt,args) INTO STRICT doc;
        doc := jsonb_build_object('explain',doc->0);
    END IF;
    RETURN jsonb_build_object('stmt',stmt,'mode',mode,'case',city,'rep',rep) || doc;
END $$;""")
        for stage in stages:
            first = 12 if stage == "page" else 1
            predicates = filters(*(f"${p}" for p in range(first, first + 4)))
            types = ["float8"] * 4
            query = (
                'SELECT COUNT(*)::bigint FROM "public"."bench_points" WHERE ('
                + predicates["intersects"]
                + ")"
            )
            if stage == "page":
                types = ["text"] * len(PROPERTIES) + types + ["int", "int"]
                query = captured
            if query.count(predicates["intersects"]) != 1:
                raise ValueError(f"captured {stage} predicate changed")
            for pred in PREDICATES:
                stmt = query.replace(predicates["intersects"], predicates[pred])
                if guarded and pred == "xy":
                    stmt = guarded_count(
                        '"public"."bench_points"', "geom", 4326, predicates
                    )
                emit(f"PREPARE {stage}_{pred}({','.join(types)}) AS {stmt};")

        for rep in range(-2, REPEATS):
            rng = random.Random(87326 + rep)
            blocks = [(m, b, s) for m in MODES for b in BOXES for s in stages]
            rng.shuffle(blocks)
            for mode, case, stage in blocks:
                args = list(map(str, BOXES[case]))
                if stage == "page":
                    args = [*(f"'{p}'" for p in PROPERTIES), *args, "100", "0"]
                params = ",".join(args).replace("'", "''")
                for pred in rng.sample(PREDICATES, len(PREDICATES)):
                    emit(
                        f"SELECT pg_temp.sample('{stage}_{pred}','{params}',{rep},'{mode}','{case}');"
                    )


def summarize(fixture, out, guarded=False):
    stages = ("count",) if guarded else STAGES
    oracle = runpy.run_path(str(HERE.parents[1] / "http-read" / "verify-pages.py"))
    stats = []
    for layout in ("original", "geographic"):
        points = oracle["fixture"](fixture, layout == "geographic")
        expected = {
            case: [
                idx
                for idx, row in points
                if xmin <= row[3] <= xmax and ymin <= row[4] <= ymax
            ]
            for case, (xmin, ymin, xmax, ymax) in BOXES.items()
        }
        records = [
            json.loads(row)
            for row in (out / f"{layout}.ndjson").read_text().splitlines()
        ]
        control, *records = records
        if (
            control["controls"] != 19
            or control["intersects_errors"]
            or control["xy_errors"]
            or control["broad_false_positives"] < 1
        ):
            raise ValueError(f"failed boundary controls: {control}")
        if guarded:
            fallback, *records = records
            if fallback != {"generic": 2, "view": 2, "point_z": 1, "point": 1}:
                raise ValueError(f"incorrect guarded counts: {fallback}")
        index = {(r["stmt"], r["mode"], r["case"], r["rep"]): r for r in records}
        arms = len(MODES) * len(stages) * len(PREDICATES) * len(BOXES)
        if len(index) != len(records) or len(index) != (REPEATS + 2) * arms:
            raise ValueError(f"unexpected samples for {layout}")
        for mode in MODES:
            for case in BOXES:
                for stage in stages:
                    values = (
                        expected[case][:100]
                        if stage == "page"
                        else [len(expected[case])]
                    )
                    a, b = [f"{stage}_{pred}" for pred in PREDICATES]
                    checks = [index[stmt, mode, case, -2] for stmt in (a, b)]
                    if (
                        any(check["values"] != values for check in checks)
                        or checks[0]["rows_digest"] != checks[1]["rows_digest"]
                    ):
                        raise ValueError(f"incorrect {layout} {mode} {case} {stage}")
                    plans = {
                        stmt: [
                            index[stmt, mode, case, rep]["explain"]
                            for rep in range(REPEATS)
                        ]
                        for stmt in (a, b)
                    }
                    times = zip(
                        (doc["Execution Time"] for doc in plans[a]),
                        (doc["Execution Time"] for doc in plans[b]),
                    )
                    pairs = list(times)
                    row = {
                        "layout": layout,
                        "mode": mode,
                        "case": case,
                        "stage": stage,
                        "matches": len(expected[case]),
                        "pairs": len(pairs),
                        "paired_delta_pct": round(
                            statistics.median(100 * (y / x - 1) for x, y in pairs), 1
                        ),
                        "xy_faster": sum(y < x for x, y in pairs),
                        "broad_false_positives": control["broad_false_positives"],
                    }
                    if guarded:
                        for doc in plans[b]:
                            arms_planned = [
                                node
                                for node in doc["Plan"]["Plans"]
                                if node["Node Type"] == "Aggregate"
                            ]
                            if (
                                [node["Actual Loops"] for node in arms_planned]
                                != [1, 0]
                                or "st_x(" not in json.dumps(arms_planned[0]).lower()
                                or "st_intersects("
                                not in json.dumps(arms_planned[1]).lower()
                            ):
                                raise ValueError(
                                    f"unexpected guarded execution for {layout} {mode} {case}"
                                )
                        total_pairs = [
                            (
                                x["Planning Time"] + x["Execution Time"],
                                y["Planning Time"] + y["Execution Time"],
                            )
                            for x, y in zip(plans[a], plans[b])
                        ]
                        row["paired_plan_and_exec_delta_pct"] = round(
                            statistics.median(
                                100 * (y / x - 1) for x, y in total_pairs
                            ),
                            1,
                        )
                        row["xy_faster_including_planning"] = sum(
                            y < x for x, y in total_pairs
                        )
                    for label, docs in zip(("baseline", "xy"), (plans[a], plans[b])):
                        row[f"{label}_ms"] = statistics.median(
                            d["Execution Time"] for d in docs
                        )
                        row[f"{label}_plan_ms"] = statistics.median(
                            d["Planning Time"] for d in docs
                        )
                        row[f"{label}_hits"] = statistics.median(
                            d["Plan"]["Shared Hit Blocks"] for d in docs
                        )
                        row[f"{label}_reads"] = statistics.median(
                            d["Plan"]["Shared Read Blocks"] for d in docs
                        )
                    stats.append(row)
    with (out / "summary.csv").open("w") as dest:
        writer = csv.DictWriter(dest, fieldnames=stats[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(stats)
    print(
        f"Verified {len(stats)} matched cells, fixture SHA-256 {hashlib.sha256(fixture.read_bytes()).hexdigest()}"
    )


if __name__ == "__main__":
    if sys.argv[1] in ("generate", "generate-guarded"):
        generate(Path(sys.argv[2]), sys.argv[1] == "generate-guarded")
    elif sys.argv[1] in ("summarize", "summarize-guarded"):
        summarize(
            Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[1] == "summarize-guarded"
        )
    else:
        sys.exit("expected generate or summarize, optionally with -guarded")
