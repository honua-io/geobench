-- Run using psql -X -q -v ON_ERROR_STOP=1 in a fresh session on the seeded fixture.
-- Each emitted SELECT gets its own transaction and transaction-local planner settings.
\set ON_ERROR_STOP on
CREATE TEMP TABLE replay_history (
    sample int, arm text, page_size int, width_degrees numeric, chosen_plan text,
    generic_calls bigint, custom_calls bigint, returned_rows int, shared_hits int,
    shared_reads int, planning_ms numeric, execution_ms numeric, access_path text
);

-- Independent histories use one captured SQL body; the isolated size-100 query
-- carries the actual SQL marker from the final server.
WITH captured(body) AS (VALUES ($body$SELECT ALL "id"::bigint AS objectid,
       NULL::text AS public_id,
       ((jsonb_build_object($1::text, "id", $2::text, "feature_name", $3::text, "category", $4::text, "status", $5::text, "priority", $6::text, "temperature", $7::text, "population", $8::text, "created_at", $9::text, "updated_at", $10::text, "country_code", $11::text, "description")))::text AS attributes,
       CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN ST_X("geom"::geometry) ELSE NULL END AS x,
       CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN ST_Y("geom"::geometry) ELSE NULL END AS y FROM (SELECT "id", "geom", "feature_name", "category", "status", "priority", "temperature", "population", "created_at", "updated_at", "country_code", "description", "id" AS "__honua_page_order_0" FROM "public"."bench_points" WHERE (ST_Intersects("geom"::geometry, ST_MakeEnvelope($12, $13, $14, $15, 4326))) ORDER BY "__honua_page_order_0" ASC LIMIT $16 OFFSET $17) AS page_source ORDER BY page_source."__honua_page_order_0" ASC$body$)
)
SELECT format('PREPARE %I (text,text,text,text,text,text,text,text,text,text,text,
               double precision,double precision,double precision,double precision,int,int) AS %s',
              statement_name,
              CASE WHEN statement_name = 'isolated100' THEN
                  replace(body, 'SELECT ALL', 'SELECT ALL /* honua:custom-point-viewport */')
              ELSE body END)
FROM captured CROSS JOIN (VALUES ('only50'), ('mixed'), ('mixed_auto'),
                                 ('isolated50'), ('isolated100')) AS arms(statement_name)
\gexec

CREATE FUNCTION pg_temp.replay(sample int, arm text, page_size int, width numeric)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    prepared_name text := CASE WHEN arm = 'isolated' THEN arm || page_size ELSE arm END;
    previous_generic bigint;
    document jsonb;
    root jsonb;
    scan_path text;
BEGIN
    PERFORM set_config('max_parallel_workers_per_gather', '0', true);
    PERFORM set_config('plan_cache_mode',
        CASE WHEN page_size = 100 AND arm IN ('mixed', 'isolated') THEN 'force_custom_plan' ELSE 'auto' END, true);
    SELECT generic_plans INTO STRICT previous_generic FROM pg_prepared_statements WHERE name = prepared_name;

    EXECUTE format($explain$EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)
        EXECUTE %I('id','feature_name','category','status','priority','temperature',
            'population','created_at','updated_at','country_code','description',%s,%s,%s,%s,%s,0)$explain$,
        prepared_name, -73.98-width/2, 40.75-width/2, -73.98+width/2, 40.75+width/2, page_size+1)
        INTO STRICT document;
    root := document->0->'Plan';
    WITH RECURSIVE nodes(node) AS (
        SELECT root UNION ALL
        SELECT item FROM nodes, jsonb_array_elements(node->'Plans') AS item
    )
    SELECT string_agg(node->>'Node Type' || COALESCE(' on ' || (node->>'Index Name'), ''), ' > ')
        INTO scan_path FROM nodes WHERE node->>'Node Type' LIKE '%Scan' AND node->>'Node Type' <> 'Subquery Scan';

    INSERT INTO replay_history
    SELECT sample, arm, page_size, width,
        CASE WHEN generic_plans = previous_generic + 1 THEN 'generic' ELSE 'custom' END,
        generic_plans, custom_plans, (root->>'Actual Rows')::int,
        (root->>'Shared Hit Blocks')::int, (root->>'Shared Read Blocks')::int,
        (document->0->>'Planning Time')::numeric, (document->0->>'Execution Time')::numeric,
        scan_path
    FROM pg_prepared_statements WHERE name = prepared_name;
END;
$$;

-- For each matched width, exercise one auto 50-only plan, one forced 100,
-- and an auto 50 with that 100 in its own statement history. The third
-- statement repeats the mixed schedule with auto for both pages. The final arm
-- retains that schedule but isolates histories using the server's SQL marker.
SELECT format('DO $step$ BEGIN PERFORM pg_temp.replay(%s,%L,%s,%s); END; $step$',
              sample, arm, page_size, (ARRAY[0.1, 5, 30])[1+(sample-1)%3])
FROM generate_series(1, 12) AS sample
CROSS JOIN (VALUES (1,'only50',50), (2,'mixed',100), (3,'mixed',50),
                   (4,'mixed_auto',100), (5,'mixed_auto',50),
                   (6,'isolated',100), (7,'isolated',50)) AS steps(ord,arm,page_size)
ORDER BY sample,ord
\gexec

COPY (SELECT * FROM replay_history ORDER BY sample, arm DESC, page_size DESC)
TO STDOUT WITH CSV HEADER;
