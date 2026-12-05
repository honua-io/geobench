#!/usr/bin/env python3
"""Generate a paired prepared-statement replay or verify/summarize its JSONL."""

import csv
import json
import random
import runpy
import statistics
import sys
from collections import defaultdict
from pathlib import Path

if not __debug__:
    sys.exit(
        "Oracle checks require enabled Python assertions. Unset PYTHONOPTIMIZE and omit -O."
    )

ORACLE = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "http-read" / "verify-pages.py")
)
CASES = {
    name: box
    for name, box, attr, offset in ORACLE["cases"]()
    if box and not attr and not offset
}
ARMS = [
    f"{shape}_{mode}"
    for shape in ("current", "candidate", "spatial")
    for mode in ("auto", "custom")
]
FIELDS = [
    "id",
    "feature_name",
    "category",
    "status",
    "priority",
    "temperature",
    "population",
    "created_at",
    "updated_at",
    "country_code",
    "description",
]
COLUMNS = ", ".join(["id", "geom", *FIELDS[1:], 'id AS "__honua_page_order_0"'])
PROPERTIES = ", ".join(f'"{field}" AS "{field}"' for field in FIELDS)
PROJECTION = f"""SELECT ALL "id"::bigint AS objectid, NULL::text AS public_id,
        ((SELECT pg_catalog.to_jsonb(__honua_properties.*)
          FROM (SELECT {PROPERTIES}) AS __honua_properties))::text AS attributes,
        CASE WHEN GeometryType("geom"::geometry)='POINT' THEN ST_X("geom"::geometry) ELSE NULL END AS x,
        CASE WHEN GeometryType("geom"::geometry)='POINT' THEN ST_Y("geom"::geometry) ELSE NULL END AS y"""
FILTER = 'ST_Intersects("geom"::geometry, ST_MakeEnvelope($1,$2,$3,$4,4326))'
BASE = f"""{PROJECTION} FROM (
    SELECT {COLUMNS} FROM public.bench_points WHERE {FILTER}
    ORDER BY "__honua_page_order_0" ASC LIMIT $5 OFFSET $6
) AS page_source ORDER BY page_source."__honua_page_order_0" ASC"""
# The widened arithmetic expression keeps ID ordering but removes the PK-index pathkey.
SPATIAL = BASE.replace(
    'ORDER BY "__honua_page_order_0" ASC LIMIT', "ORDER BY (id::bigint + 0) ASC LIMIT"
)
CANDIDATE = f"""{PROJECTION} FROM (
WITH head AS MATERIALIZED (
    SELECT * FROM (SELECT {COLUMNS} FROM public.bench_points ORDER BY id LIMIT 2048) AS id_prefix
    WHERE {FILTER} ORDER BY "__honua_page_order_0" ASC LIMIT $5
)
    (SELECT * FROM head WHERE (SELECT count(*) FROM head) = $5)
    UNION ALL
    (SELECT {COLUMNS} FROM public.bench_points WHERE (SELECT count(*) FROM head) < $5
        AND {FILTER} ORDER BY (id::bigint + 0) LIMIT $5)
) AS page_source ORDER BY page_source."__honua_page_order_0" ASC"""
# The candidate is only eligible at OFFSET 0. The signature mirrors the production statement.
PREAMBLE = """
SET max_parallel_workers_per_gather=0;
CREATE FUNCTION pg_temp.sample(arm text, sample int, city text, args text) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE doc jsonb; previous_generic bigint; is_generic boolean; sql text;
BEGIN
    PERFORM set_config('plan_cache_mode', CASE WHEN arm LIKE '%custom' THEN 'force_custom_plan' ELSE 'auto' END, true);
    SELECT generic_plans INTO STRICT previous_generic FROM pg_prepared_statements WHERE name=arm;
    sql := format('EXPLAIN (ANALYZE, BUFFERS, SERIALIZE TEXT, TIMING OFF, FORMAT JSON) EXECUTE %I(%s)', arm, args);
    EXECUTE sql INTO STRICT doc;
    SELECT generic_plans > previous_generic INTO STRICT is_generic FROM pg_prepared_statements WHERE name=arm;
    RETURN jsonb_build_object('arm',arm, 'sample',sample, 'case',city, 'generic',is_generic, 'explain',doc->0);
END $$;
CREATE FUNCTION pg_temp.contract(arm text, city text, args text) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE result record; rows jsonb := '[]';
BEGIN
    PERFORM set_config('plan_cache_mode', CASE WHEN arm LIKE '%custom' THEN 'force_custom_plan' ELSE 'auto' END, true);
    FOR result IN EXECUTE format('EXECUTE %I(%s)',arm,args) LOOP
        rows := rows || jsonb_build_array(to_jsonb(result));
    END LOOP;
    RETURN jsonb_build_object('arm',arm,'case',city,'rows',rows);
END $$;
"""


def generate(output):
    with output.open("w") as sql:
        print(PREAMBLE, file=sql)
        for arm in ARMS:
            query = {"current": BASE, "candidate": CANDIDATE, "spatial": SPATIAL}[
                arm.split("_")[0]
            ]
            print(
                f"PREPARE {arm}(float8,float8,float8,float8,int,int) AS {query};",
                file=sql,
            )
        # Within each case all arms run back-to-back in a shuffled order.
        for sample in range(-1, 10):
            rng = random.Random(49162 + sample)
            names = list(CASES)
            rng.shuffle(names)
            for name in names:
                args = ",".join(f"{coord:.4f}" for coord in CASES[name]) + ",101,0"
                arms = ARMS.copy()
                rng.shuffle(arms)
                for arm in arms:
                    print(
                        f"SELECT pg_temp.sample('{arm}',{sample},'{name}','{args}');",
                        file=sql,
                    )
        for name, box in CASES.items():
            args = ",".join(f"{c:.4f}" for c in box) + ",101,0"
            for arm in ARMS:
                print(f"SELECT pg_temp.contract('{arm}','{name}','{args}');", file=sql)


def generate_jit(output):
    """Isolate compile time on the two broad original-ID forced-custom queries."""
    with output.open("w") as sql:
        print(PREAMBLE.replace("TIMING OFF", "TIMING ON"), file=sql)
        print(
            "SELECT jsonb_build_object('jit_above_cost', current_setting('jit_above_cost'));",
            file=sql,
        )
        for arm, query in (("candidate_custom", CANDIDATE), ("current_custom", BASE)):
            print(
                f"PREPARE {arm}(float8,float8,float8,float8,int,int) AS {query};",
                file=sql,
            )
        for sample in range(8):
            rng = random.Random(28474 + sample)
            cases = [name for name in CASES if name.startswith(("bbox-5-", "bbox-30-"))]
            rng.shuffle(cases)
            for name in cases:
                args = ",".join(f"{coord:.4f}" for coord in CASES[name]) + ",101,0"
                pairs = [
                    (arm, jit)
                    for arm in ("candidate_custom", "current_custom")
                    for jit in ("on", "off")
                ]
                rng.shuffle(pairs)
                for arm, jit in pairs:
                    print(f"SET jit={jit};", file=sql)
                    print(
                        f"SELECT jsonb_build_object('jit_enabled',current_setting('jit'))"
                        f" || pg_temp.sample('{arm}',{sample},'{name}','{args}');",
                        file=sql,
                    )


def summarize_jit(out):
    grouped = defaultdict(list)
    with (out / "jit.ndjson").open() as stream:
        settings = json.loads(next(stream))
        for line in stream:
            rec = json.loads(line)
            if rec["sample"] == 0:
                continue
            plan = rec["explain"]["Plan"]
            assert plan["Actual Rows"] == 101 and not rec["generic"]
            key = (rec["case"].split("-")[1], rec["arm"], rec["jit_enabled"])
            grouped[key].append(rec["explain"])
    assert len(grouped) == 8
    with (out / "jit-summary.csv").open("w") as csvfile:
        writer = csv.writer(csvfile, lineterminator="\n")
        writer.writerow(
            [
                "width",
                "arm",
                "jit_enabled",
                "samples",
                "jit_above_cost",
                "median_execution_ms",
                "median_jit_ms",
                "median_shared_blocks",
            ]
        )
        for (width, arm, enabled), docs in sorted(grouped.items()):
            assert len(docs) == 35
            writer.writerow(
                [
                    width,
                    arm,
                    enabled,
                    len(docs),
                    settings["jit_above_cost"],
                    statistics.median(d["Execution Time"] for d in docs),
                    statistics.median(
                        d.get("JIT", {}).get("Timing", {}).get("Total", 0) for d in docs
                    ),
                    statistics.median(
                        d["Plan"]["Shared Hit Blocks"] + d["Plan"]["Shared Read Blocks"]
                        for d in docs
                    ),
                ]
            )


def plans(node):
    yield node
    for child in node.get("Plans", ()):
        yield from plans(child)


def summarize(fixture, out):
    comparisons = []
    by_case = []
    for layout in ("original", "geographic"):
        seed = ORACLE["fixture"](fixture, layout == "geographic")
        expected = {}
        for name, box in CASES.items():
            _, rows, _ = ORACLE["make_query"]("", seed, box, None, 0)
            expected[name] = rows[:101]
        contracts = defaultdict(dict)
        samples = {}
        with (out / f"{layout}.ndjson").open() as stream:
            for line in stream:
                rec = json.loads(line)
                case, arm = rec["case"], rec["arm"]
                if "rows" in rec:
                    contracts[case][arm] = rec["rows"]
                    continue
                if rec["sample"] <= 0:
                    continue
                doc = rec["explain"]
                root = doc["Plan"]
                assert root["Actual Rows"] == len(expected[case])
                index_nodes = [
                    n for n in plans(root) if "Index Name" in n and n["Actual Loops"]
                ]
                samples[case, rec["sample"], arm] = {
                    "exec_ms": doc["Execution Time"],
                    "plan_ms": doc["Planning Time"],
                    "blocks": root["Shared Hit Blocks"] + root["Shared Read Blocks"],
                    "reads": root["Shared Read Blocks"],
                    "generic": int(rec["generic"]),
                    "indexes": "+".join(n["Index Name"] for n in index_nodes),
                }
        assert len(samples) == 9 * 16 * len(ARMS) and set(contracts) == set(CASES)
        for case, outputs in contracts.items():
            reference = outputs["current_auto"]
            assert set(outputs) == set(ARMS) and all(
                rows == reference for rows in outputs.values()
            )
            assert [v["objectid"] for v in reference] == [i for i, _ in expected[case]]
            for rec, (row_id, (name, category, temp, x, y)) in zip(
                reference, expected[case]
            ):
                props = json.loads(rec["attributes"])
                assert set(props) == set(FIELDS) and (
                    props["id"],
                    props["feature_name"],
                    props["category"],
                    props["temperature"],
                ) == (row_id, name, category, temp)
                assert rec["public_id"] is None and (rec["x"], rec["y"]) == (x, y)
        for case in CASES:
            for arm in ARMS:
                vals = [samples[case, rep, arm] for rep in range(1, 10)]
                by_case.append(
                    {
                        "layout": layout,
                        "case": case,
                        "arm": arm,
                        "rows": len(expected[case]),
                        **{
                            k: statistics.median(v[k] for v in vals)
                            for k in ("exec_ms", "plan_ms", "blocks", "reads")
                        },
                        "generic_of_9": sum(v["generic"] for v in vals),
                        "active_indexes": "|".join(
                            sorted({v["indexes"] for v in vals})
                        ),
                    }
                )
        for group in ("0.1", "5", "30", "empty"):
            cases = [
                case
                for case in CASES
                if case == group or case.startswith(f"bbox-{group}-")
            ]
            for mode in ("auto", "custom"):
                for baseline, alternative in (
                    ("current", "candidate"),
                    ("current", "spatial"),
                    ("spatial", "candidate"),
                ):
                    pairs = [
                        (
                            samples[c, r, f"{baseline}_{mode}"],
                            samples[c, r, f"{alternative}_{mode}"],
                        )
                        for c in cases
                        for r in range(1, 10)
                    ]
                    comparisons.append(
                        {
                            "layout": layout,
                            "width": group,
                            "plan_mode": mode,
                            "baseline": baseline,
                            "alternative": alternative,
                            "pairs": len(pairs),
                            **{
                                f"{which}_{k}": round(
                                    statistics.median(pair[i][k] for pair in pairs), 3
                                )
                                for i, which in enumerate(("baseline", "alternative"))
                                for k in ("exec_ms", "plan_ms", "blocks")
                            },
                            "paired_exec_delta_ms": round(
                                statistics.median(
                                    b["exec_ms"] - a["exec_ms"] for a, b in pairs
                                ),
                                3,
                            ),
                            "paired_exec_pct": round(
                                100
                                * statistics.median(
                                    b["exec_ms"] / a["exec_ms"] - 1 for a, b in pairs
                                ),
                                1,
                            ),
                            "alternative_faster": sum(
                                b["exec_ms"] < a["exec_ms"] for a, b in pairs
                            ),
                        }
                    )
    for filename, rows in (("summary.csv", comparisons), ("cases.csv", by_case)):
        with (out / filename).open("w") as out_file:
            writer = csv.DictWriter(
                out_file, fieldnames=list(rows[0]), lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(rows)
    print("192 ordered page/arm contracts matched; 1,728 timed plans verified.")


if __name__ == "__main__":
    if sys.argv[1] == "generate":
        generate(Path(sys.argv[2]))
    elif sys.argv[1] == "generate-jit":
        generate_jit(Path(sys.argv[2]))
    elif sys.argv[1] == "summarize-jit":
        summarize_jit(Path(sys.argv[2]))
    else:
        summarize(Path(sys.argv[2]), Path(sys.argv[3]))
