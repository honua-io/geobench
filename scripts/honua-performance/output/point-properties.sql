\set ON_ERROR_STOP on
-- Run in a new psql session against the generated GeoBench 100k-point fixture.
SET timezone = 'UTC';
SET max_parallel_workers_per_gather = 0;
SET jit = off;
SET plan_cache_mode = force_custom_plan;

CREATE TEMP VIEW probe_page AS
SELECT *
FROM public.bench_points
WHERE ST_Intersects(geom::geometry, ST_MakeEnvelope(-76.48, 38.25, -71.48, 43.25, 4326))
ORDER BY id LIMIT 101;

-- Use identical fields, coordinates, bounds and order across the three query shapes.
DO $$
DECLARE
    fields text[] := ARRAY['id','feature_name','category','status','priority','temperature',
                           'population','created_at','updated_at','country_code','description'];
    field_list text;
    pairs text;
    arm text;
    expression text;
BEGIN
    SELECT string_agg(format('p.%I', f), ', ' ORDER BY pos),
           string_agg(format('%L::text, p.%I', f, f), ', ' ORDER BY pos)
    INTO field_list, pairs FROM unnest(fields) WITH ORDINALITY AS cols(f,pos);
    FOR arm, expression IN
        SELECT * FROM (VALUES
           ('current_jsonb', format('jsonb_build_object(%s)::text', pairs)),
           ('text_json', format('json_build_object(%s)::text', pairs)),
           ('row_json', format('row_to_json((SELECT r FROM (SELECT %s) AS r))::text', field_list))
        ) AS variants(name, expr)
    LOOP
        EXECUTE format('CREATE TEMP VIEW %I AS
            SELECT p.id::bigint AS objectid, NULL::text AS public_id, %s AS attributes,
                   CASE WHEN GeometryType(p.geom::geometry) = ''POINT'' THEN ST_X(p.geom::geometry) END AS x,
                   CASE WHEN GeometryType(p.geom::geometry) = ''POINT'' THEN ST_Y(p.geom::geometry) END AS y
            FROM probe_page p ORDER BY p.id', arm, expression);
    END LOOP;
END $$;

DO $$
DECLARE matching integer;
BEGIN
    SELECT count(*) INTO matching FROM current_jsonb b
    JOIN text_json t USING (objectid) JOIN row_json r USING (objectid)
    WHERE (b.x, b.y, b.public_id, b.attributes::jsonb)
          IS NOT DISTINCT FROM (t.x, t.y, t.public_id, t.attributes::jsonb)
      AND (b.x, b.y, b.public_id, b.attributes::jsonb)
          IS NOT DISTINCT FROM (r.x, r.y, r.public_id, r.attributes::jsonb);
    IF matching <> 101 THEN RAISE EXCEPTION 'Only % equivalent rows', matching; END IF;
END $$;

CREATE TEMP TABLE measurements (round_number integer, arm text, execution_ms numeric);
DO $$
DECLARE
    arms text[] := ARRAY['current_jsonb','text_json','row_json'];
    arm text;
    position integer;
    round_number integer;
    result json;
BEGIN
    -- Each six-round block includes all six permutations. Discard the first block.
    FOR round_number IN 0..41 LOOP
        FOR position IN 0..2 LOOP
            arm := arms[1 + (round_number + CASE WHEN round_number % 6 < 3
                                                  THEN position ELSE 2 - position END) % 3];
            EXECUTE format('EXPLAIN (ANALYZE, TIMING OFF, SERIALIZE BINARY, FORMAT JSON)
                            SELECT * FROM %I', arm) INTO result;
            IF round_number >= 6 THEN
                INSERT INTO measurements VALUES (round_number, arm, (result->0->>'Execution Time')::numeric);
            END IF;
        END LOOP;
    END LOOP;
END $$;

SELECT arm, count(*) AS samples,
       round(percentile_cont(0.25) WITHIN GROUP (ORDER BY execution_ms)::numeric, 3) AS p25_ms,
       round(percentile_cont(0.5) WITHIN GROUP (ORDER BY execution_ms)::numeric, 3) AS p50_ms,
       round(percentile_cont(0.75) WITHIN GROUP (ORDER BY execution_ms)::numeric, 3) AS p75_ms
FROM measurements GROUP BY arm ORDER BY arm;
