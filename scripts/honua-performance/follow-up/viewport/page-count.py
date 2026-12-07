#!/usr/bin/env python3
"""Replay a source-backed first page and its conditional exact count on one snapshot."""

import csv
import json
import random
import runpy
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
POINT = runpy.run_path(str(HERE / "point-filter.py"))
BOXES, PROPERTIES, MODES = (POINT[k] for k in ("BOXES", "PROPERTIES", "MODES"))
ARMS = ("separate", "windowed", "matched_ids")
REPEATS = 9
TABLE = '"public"."bench_points"'


def queries():
    original = (HERE / "ogc-page.sql").read_text().split("\n", 1)[1].strip()
    projection, inner = original.split(" FROM (SELECT ")
    columns, rest = inner.split(f" FROM {TABLE} WHERE ")
    predicate, _ = rest.split(' ORDER BY "__honua_page_order_0" ASC LIMIT ')
    bounds = POINT["filters"]("$1", "$2", "$3", "$4")["intersects"]
    return {
        "separate": original,
        "exact_count": f"SELECT COUNT(*) AS n FROM {TABLE} WHERE {bounds}",
        "windowed": original.replace(
            " FROM (SELECT ",
            ", page_source.matched_total FROM (SELECT COUNT(*) OVER () AS matched_total, ",
        ),
        "matched_ids": f"""WITH matched AS MATERIALIZED
            (SELECT "id" FROM {TABLE} WHERE {predicate}),
            page_keys AS (SELECT "id" FROM matched ORDER BY "id" LIMIT $16 OFFSET $17)
            {projection}, (SELECT COUNT(*) FROM matched) AS matched_total
            FROM (SELECT {columns} FROM {TABLE} JOIN page_keys USING ("id")) AS page_source
            ORDER BY page_source."__honua_page_order_0" ASC""",
    }


SAMPLE = """
SET max_parallel_workers_per_gather=0;
CREATE FUNCTION pg_temp.sample(arm text, mode text, rep int, city text, args text, bounds text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    page_stmt text := format('EXECUTE %I(%s)', arm, args);
    count_stmt text := format('EXECUTE exact_count(%s)', bounds);
    prefix text := 'EXPLAIN (ANALYZE, BUFFERS, SERIALIZE TEXT, TIMING OFF, FORMAT JSON) ';
    p jsonb; c jsonb; r record; n bigint; ids bigint[] := '{}';
    totals bigint[] := '{}'; digest text := ''; body jsonb;
BEGIN
    PERFORM set_config('plan_cache_mode','force_' || mode || '_plan',true);
    IF rep = -2 THEN
        FOR r IN EXECUTE page_stmt LOOP
            ids := array_append(ids,r.objectid);
            IF arm <> 'separate' THEN
                totals := array_append(totals, (to_jsonb(r)->>'matched_total')::bigint);
            END IF;
            digest := digest || md5((to_jsonb(r)-'matched_total')::text);
        END LOOP;
        IF arm = 'separate' THEN
            IF cardinality(ids) = 100 THEN EXECUTE count_stmt INTO STRICT n;
            ELSE n := cardinality(ids); END IF;
        END IF;
        body := jsonb_build_object('ids',ids,'row_digest',md5(digest),'totals',totals,'separate_total',n);
    ELSE
        EXECUTE prefix || page_stmt INTO STRICT p;
        IF arm = 'separate' AND (p->0->'Plan'->>'Actual Rows')::int = 100 THEN
            EXECUTE prefix || count_stmt INTO STRICT c;
        END IF;
        body := jsonb_build_object('page',p->0,'count',c->0);
    END IF;
    RETURN jsonb_build_object('arm',arm,'mode',mode,'rep',rep,'case',city) || body;
END $$;
"""


def generate(path):
    with path.open("w") as sql:
        print(SAMPLE, file=sql)
        for arm, query in queries().items():
            types = ["float8"] * 4
            if arm != "exact_count":
                types = ["text"] * len(PROPERTIES) + types + ["int", "int"]
            print(f"PREPARE {arm}({','.join(types)}) AS {query};", file=sql)
        for rep in range(-2, REPEATS):
            rng = random.Random(19458 + rep)
            blocks = [(mode, case) for mode in MODES for case in BOXES]
            rng.shuffle(blocks)
            for mode, case in blocks:
                bounds = ",".join(map(str, BOXES[case]))
                args = ",".join([*(f"''{p}''" for p in PROPERTIES), bounds, "100", "0"])
                for arm in rng.sample(ARMS, len(ARMS)):
                    print(
                        f"SELECT pg_temp.sample('{arm}','{mode}',{rep},'{case}','{args}','{bounds}');",
                        file=sql,
                    )


def summarize(fixture, out):
    oracle = runpy.run_path(str(HERE.parents[1] / "http-read" / "verify-pages.py"))
    rows = []
    for layout in ("original", "geographic"):
        seed = oracle["fixture"](fixture, layout == "geographic")
        recs = [
            json.loads(s) for s in (out / f"{layout}.ndjson").read_text().splitlines()
        ]
        index = {(r["mode"], r["case"], r["arm"], r["rep"]): r for r in recs}
        if len(recs) != len(index) or len(recs) != len(MODES) * len(BOXES) * len(
            ARMS
        ) * (REPEATS + 2):
            raise ValueError(f"Incomplete replay for {layout}")
        for mode in MODES:
            for case, box in BOXES.items():
                matches = oracle["make_query"]("", seed, box, None, 0)[1]
                ids = [i for i, _ in matches[:100]]
                ref = index[mode, case, "separate", -2]
                if ref["separate_total"] != len(matches):
                    raise ValueError(f"Incorrect separate count for {case}")
                metrics = {}
                for arm in ARMS:
                    check = index[mode, case, arm, -2]
                    if check["row_digest"] != ref["row_digest"] or check["ids"] != ids:
                        raise ValueError(
                            f"Page content or order mismatch for {layout} {mode} {arm} {case}"
                        )
                    if arm != "separate" and check["totals"] != [len(matches)] * len(
                        ids
                    ):
                        raise ValueError(
                            f"Count mismatch for {layout} {mode} {arm} {case}"
                        )
                    timings, hits, temp = [], [], []
                    for rep in range(REPEATS):
                        trial = index[mode, case, arm, rep]
                        if (trial["count"] is not None) != (
                            arm == "separate" and len(ids) == 100
                        ):
                            raise ValueError("Conditional count mismatch")
                        if trial["page"]["Plan"]["Actual Rows"] != len(ids):
                            raise ValueError("Unexpected page length during timing")
                        plans = [
                            v for v in (trial["page"], trial["count"]) if v is not None
                        ]
                        timings.append(
                            sum(p["Planning Time"] + p["Execution Time"] for p in plans)
                        )
                        hits.append(sum(p["Plan"]["Shared Hit Blocks"] for p in plans))
                        temp.append(
                            sum(p["Plan"]["Temp Written Blocks"] for p in plans)
                        )
                    metrics[arm] = timings
                    baseline = metrics["separate"]
                    rows.append(
                        {
                            "layout": layout,
                            "plan": mode,
                            "case": case,
                            "arm": arm,
                            "matches": len(matches),
                            "pairs": REPEATS,
                            "median_ms": round(statistics.median(timings), 3),
                            "paired_delta_pct": round(
                                statistics.median(
                                    100 * (b / a - 1) for a, b in zip(baseline, timings)
                                ),
                                1,
                            ),
                            "faster": sum(b < a for a, b in zip(baseline, timings)),
                            "hits": statistics.median(hits),
                            "temp_written": statistics.median(temp),
                        }
                    )
    with (out / "summary.csv").open("w") as dest:
        w = csv.DictWriter(dest, fieldnames=rows[0], lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print(
        f"Verified {len(rows)} ordered-page/count contracts and {len(rows) * REPEATS} timed trials."
    )


if __name__ == "__main__":
    if sys.argv[1] == "generate":
        generate(Path(sys.argv[2]))
    elif sys.argv[1] == "summarize":
        summarize(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        sys.exit("expected generate or summarize")
