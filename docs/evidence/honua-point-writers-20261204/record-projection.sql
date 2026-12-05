-- Isolate the SELECT-list work after the candidate page is known.
-- Run in one dedicated PostgreSQL session with psql -XqAt -v ON_ERROR_STOP=1.
SET timezone = 'UTC';
SET jit = off;
CREATE TEMP TABLE point_page AS
SELECT n AS id, ('feature_' || n)::varchar(100) AS feature_name,
       (ARRAY['park','office','retail'])[1+n%3]::varchar(20) AS category,
       (ARRAY['active','inactive'])[1+n%2]::varchar(20) AS status,
       n % 5 AS priority, n / 3.0::double precision AS temperature,
       n * 123 AS population,
       timestamptz '2025-01-01 00:00:00+00' + n * interval '1 day' AS created_at,
       timestamptz '2025-02-01 00:00:00+00' + n * interval '1 day' AS updated_at,
       'US'::char(2) AS country_code, ('descriptive text for feature ' || n) AS description
FROM generate_series(1,101) AS n;
ANALYZE point_page;

DO $prepare$
DECLARE
  all_keys text[] := ARRAY['id','feature_name','category','status','priority','temperature',
                          'population','created_at','updated_at','country_code','description'];
  full_terms text[] := '{}';
  record_terms text[] := '{}';
  key text;
BEGIN
  FOREACH key IN ARRAY all_keys LOOP
    full_terms := array_append(full_terms, format('%L::text, %I', key, key));
    record_terms := array_append(record_terms, format('%I AS %I', key, key));
  END LOOP;
  EXECUTE format('PREPARE full_json AS SELECT jsonb_build_object(%s)::text AS payload FROM point_page',
                 array_to_string(full_terms, ','));
  EXECUTE format('PREPARE record_json AS SELECT (SELECT pg_catalog.to_jsonb(properties.*) FROM (SELECT %s) properties)::text AS payload FROM point_page',
                 array_to_string(record_terms, ','));
END
$prepare$;
CREATE TEMP TABLE full_results AS EXECUTE full_json;
CREATE TEMP TABLE record_results AS EXECUTE record_json;
DO $$ BEGIN
  IF EXISTS (SELECT payload FROM full_results EXCEPT ALL SELECT payload FROM record_results)
    OR EXISTS (SELECT payload FROM record_results EXCEPT ALL SELECT payload FROM full_results) THEN
    RAISE EXCEPTION 'Canonical JSONB text differs';
  END IF;
END $$;

CREATE FUNCTION pg_temp.measure(arm text) RETURNS double precision LANGUAGE plpgsql AS $$
DECLARE plan json;
BEGIN
  EXECUTE format('EXPLAIN (ANALYZE, TIMING OFF, %s FORMAT JSON) EXECUTE %I',
    CASE WHEN current_setting('server_version_num')::integer >= 170000 THEN 'SERIALIZE BINARY,' ELSE '' END,
    arm) INTO plan;
  IF (plan->0->'Plan'->>'Actual Rows')::numeric <> 101 THEN
    RAISE EXCEPTION 'Incomplete fixture';
  END IF;
  RETURN (plan->0->>'Execution Time')::double precision;
END $$;

SELECT 'version|' || version();
SELECT 'round|arm|ms_per_101_rows';
-- Five warm-up pairs. Each measured pair reverses the preceding pair's order.
DO $$ BEGIN FOR n IN 1..5 LOOP
  PERFORM pg_temp.measure('full_json');
  PERFORM pg_temp.measure('record_json');
END LOOP; END $$;
DO $$
DECLARE arm text; n integer;
BEGIN
  CREATE TEMP TABLE samples (seq serial, round integer, arm text, ms double precision);
  FOR n IN 1..30 LOOP
    FOREACH arm IN ARRAY (CASE WHEN n % 2 = 1 THEN ARRAY['full_json','record_json']
                             ELSE ARRAY['record_json','full_json'] END) LOOP
      INSERT INTO samples(round,arm,ms) VALUES(n,arm,pg_temp.measure(arm));
    END LOOP;
  END LOOP;
END $$;
SELECT round,arm,ms FROM samples ORDER BY seq;
