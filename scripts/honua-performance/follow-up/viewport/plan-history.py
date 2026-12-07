#!/usr/bin/env python3
"""Replay first-page and exact-count prepared statements with independent plan histories."""

import csv
import json
import random
import runpy
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAGE = runpy.run_path(str(HERE / "page-count.py"))
BOXES, PROPERTIES = PAGE["BOXES"], PAGE["PROPERTIES"]
ARMS = ("current", "custom_page", "matched_ids", "key_window")
HISTORIES = {
    "medium_only": ("medium",),
    "small_only": ("small",),
    "varied": tuple(BOXES),
}
WARM_ROUNDS, ROUNDS = 8, 9

# Absolute counters include warmup. Read each on this session immediately before
# and after exactly one execution to distinguish cache selection from plan shape.
SAMPLE = """
SET max_parallel_workers_per_gather=0;
CREATE FUNCTION pg_temp.plan_once(stmt text, args text) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE g bigint; c bigint; dg bigint; dc bigint; doc jsonb;
BEGIN
    SELECT generic_plans,custom_plans INTO STRICT g,c FROM pg_prepared_statements WHERE name=stmt;
    EXECUTE format('EXPLAIN (ANALYZE, BUFFERS, SERIALIZE TEXT, TIMING OFF, FORMAT JSON) EXECUTE %I(%s)',stmt,args) INTO STRICT doc;
    SELECT generic_plans-g,custom_plans-c INTO STRICT dg,dc FROM pg_prepared_statements WHERE name=stmt;
    IF dg+dc <> 1 THEN RAISE EXCEPTION 'Unexpected plan counters for %: %, %',stmt,dg,dc; END IF;
    RETURN jsonb_build_object('generic', dg=1, 'plan',doc->0);
END $$;
CREATE FUNCTION pg_temp.sample(arm text, args text, bounds text, verify boolean) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE p jsonb; c jsonb; r record; ids bigint[] := '{}'; digest text := ''; n bigint; actual bigint;
BEGIN
    PERFORM set_config('plan_cache_mode',CASE WHEN arm='custom_page' THEN 'force_custom_plan' ELSE 'auto' END,true);
    IF verify THEN
        FOR r IN EXECUTE format('EXECUTE %I(%s)',arm,args) LOOP
            ids := array_append(ids,r.objectid);
            IF arm IN ('matched_ids','key_window') THEN
                actual := (to_jsonb(r)->>'matched_total')::bigint;
                IF actual IS NULL OR (n IS NOT NULL AND actual <> n) THEN RAISE EXCEPTION 'Incorrect totals'; END IF;
                n := actual;
            END IF;
            digest := digest || md5((to_jsonb(r)-'matched_total')::text);
        END LOOP;
        IF arm IN ('current','custom_page') AND cardinality(ids)=100 THEN
            PERFORM set_config('plan_cache_mode','auto',true);
            EXECUTE format('EXECUTE %I(%s)',arm || '_count',bounds) INTO STRICT n;
        END IF;
        RETURN jsonb_build_object('ids',ids,'digest',md5(digest),'total',coalesce(n,cardinality(ids)));
    END IF;
    p := pg_temp.plan_once(arm,args);
    IF arm IN ('current','custom_page') AND (p->'plan'->'Plan'->>'Actual Rows')::int=100 THEN
        PERFORM set_config('plan_cache_mode','auto',true);
        c := pg_temp.plan_once(arm || '_count',bounds);
    END IF;
    RETURN jsonb_build_object('page',p,'count',c);
END $$;
"""


def statements():
    parts = PAGE["queries"]()
    original = parts["separate"]
    table = PAGE["TABLE"]
    projection, inner = original.split(" FROM (SELECT ")
    cols, tail = inner.split(f" FROM {table} WHERE ")
    predicate, _ = tail.split(' ORDER BY "__honua_page_order_0" ASC LIMIT ')
    keys = f"""SELECT "id", COUNT(*) OVER () AS matched_total
        FROM {table} WHERE {predicate} ORDER BY "id" LIMIT $16 OFFSET $17"""
    key_window = f"""{projection}, page_source.matched_total FROM
        (SELECT {cols}, page_keys.matched_total FROM {table}
        JOIN ({keys}) AS page_keys USING ("id")) AS page_source
        ORDER BY page_source."__honua_page_order_0" ASC"""
    return {
        "current": original,
        "custom_page": original,
        "matched_ids": parts["matched_ids"],
        "key_window": key_window,
        "current_count": parts["exact_count"],
        "custom_page_count": parts["exact_count"],
    }


def generate(path):
    queries = statements()
    with path.open("w") as sql:
        print(SAMPLE, file=sql)
        for history, cases in HISTORIES.items():
            print("DEALLOCATE ALL;", file=sql)
            for name, query in queries.items():
                types = ["float8"] * 4
                if not name.endswith("_count"):
                    types = ["text"] * len(PROPERTIES) + types + ["int", "int"]
                print(f"PREPARE {name}({','.join(types)}) AS {query};", file=sql)
            for rep in range(-WARM_ROUNDS, ROUNDS + 1):
                # Execute the contract pass after timing to preserve the prepared histories.
                verify = rep == ROUNDS
                rng = random.Random(94181 + rep)
                for case in rng.sample(cases, len(cases)):
                    bounds = ",".join(map(str, BOXES[case]))
                    args = ",".join(
                        [*(f"''{p}''" for p in PROPERTIES), bounds, "100", "0"]
                    )
                    for arm in rng.sample(ARMS, len(ARMS)):
                        print(
                            f"SELECT jsonb_build_object('history','{history}','rep',{rep},'case','{case}','arm','{arm}')"
                            f" || pg_temp.sample('{arm}','{args}','{bounds}',{str(verify).lower()});",
                            file=sql,
                        )


def summarize(fixture, out):
    oracle = runpy.run_path(str(HERE.parents[1] / "http-read" / "verify-pages.py"))
    output = []
    for layout in ("original", "geographic"):
        seed = oracle["fixture"](fixture, layout == "geographic")
        records = [
            json.loads(line)
            for line in (out / f"{layout}.ndjson").read_text().splitlines()
        ]
        index = {(r["history"], r["case"], r["arm"], r["rep"]): r for r in records}
        expected = (
            sum(map(len, HISTORIES.values())) * len(ARMS) * (WARM_ROUNDS + ROUNDS + 1)
        )
        if len(records) != len(index) or len(index) != expected:
            raise ValueError(f"Incomplete history on {layout}")
        for history, cases in HISTORIES.items():
            for case in cases:
                matches = oracle["make_query"]("", seed, BOXES[case], None, 0)[1]
                ids = [i for i, _ in matches[:100]]
                reference = index[history, case, "current", ROUNDS]
                for arm in ARMS:
                    check = index[history, case, arm, ROUNDS]
                    if (check["ids"], check["total"], check["digest"]) != (
                        ids,
                        len(matches),
                        reference["digest"],
                    ):
                        raise ValueError(
                            f"Incorrect content for {layout} {history} {case} {arm}"
                        )
                    timings, generic_page, generic_count = [], [], []
                    for rep in range(-WARM_ROUNDS, ROUNDS):
                        entry = index[history, case, arm, rep]
                        page, count = entry["page"], entry["count"]
                        if (count is not None) != (
                            arm in ("current", "custom_page") and len(ids) == 100
                        ):
                            raise ValueError("Incorrect conditional count")
                        if page["plan"]["Plan"]["Actual Rows"] != len(ids):
                            raise ValueError("Incorrect timed page size")
                        if arm == "custom_page" and page["generic"]:
                            raise ValueError("Expected forced custom page")
                        if rep >= 0:
                            timings.append(
                                sum(
                                    p["plan"]["Planning Time"]
                                    + p["plan"]["Execution Time"]
                                    for p in (page, count)
                                    if p is not None
                                )
                            )
                            generic_page.append(page["generic"])
                            if count is not None:
                                generic_count.append(count["generic"])
                    if arm == "current":
                        baseline = timings
                    output.append(
                        {
                            "layout": layout,
                            "history": history,
                            "case": case,
                            "arm": arm,
                            "matches": len(matches),
                            "pairs": ROUNDS,
                            "generic_pages": sum(generic_page),
                            "generic_counts": sum(generic_count),
                            "count_calls": len(generic_count),
                            "median_ms": round(statistics.median(timings), 3),
                            "paired_delta_pct": round(
                                statistics.median(
                                    100 * (b / a - 1) for a, b in zip(baseline, timings)
                                ),
                                1,
                            ),
                            "faster": sum(b < a for a, b in zip(baseline, timings)),
                        }
                    )
    with (out / "summary.csv").open("w") as dest:
        writer = csv.DictWriter(dest, fieldnames=output[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(output)
    print(
        f"Verified {len(output)} contracts and {len(output) * ROUNDS} timed first pages."
    )


if __name__ == "__main__":
    if sys.argv[1] == "generate":
        generate(Path(sys.argv[2]))
    elif sys.argv[1] == "summarize":
        summarize(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        sys.exit("expected generate or summarize")
