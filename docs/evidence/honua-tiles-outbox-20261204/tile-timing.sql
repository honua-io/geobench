\set ON_ERROR_STOP on
\pset pager off
SELECT version(), postgis_lib_version();
SET max_parallel_workers_per_gather = 0;
SET jit = off;
-- Deterministic typed points, in meters, with distinct quantized positions in z14/x8192/y8192.
CREATE TEMP TABLE point_fixture (objectid bigint PRIMARY KEY, geom geometry(Point,3857), attributes jsonb);
INSERT INTO point_fixture
SELECT i+1,
       ST_SetSRID(ST_Point(ST_XMin(tile) + (0.5 + (i % 200)) * (ST_XMax(tile) - ST_XMin(tile)) / 200,
                           ST_YMin(tile) + (0.5 + (i / 200)) * (ST_YMax(tile) - ST_YMin(tile)) / 150),3857),
       jsonb_build_object('label',md5(i::text)||md5((i+30000)::text)||md5((i+60000)::text)||md5((i+90000)::text))
FROM generate_series(0,29999) AS s(i) CROSS JOIN (SELECT ST_TileEnvelope(14,8192,8192) AS tile) AS b;
ANALYZE point_fixture;
-- Use the mapped reader's objectid attribute (no feature id argument), geometry fallback and 4096/256 grid.
-- At zoom 14 the built-in zoom floor is zero. Scale is multiplied by tile width / extent.
-- Order is explicit to make byte comparisons stable. Scope is the encoder and byte budget only.
CREATE FUNCTION pg_temp.point_tile(sample_rows integer, scale integer, full_pass boolean)
RETURNS bytea LANGUAGE plpgsql AS $fn$
DECLARE env geometry := ST_TileEnvelope(14,8192,8192);
        tolerance double precision := (ST_XMax(env)-ST_XMin(env))/4096 * scale;
        result bytea;
BEGIN
  IF full_pass THEN
    SELECT ST_AsMVT(t,'layer',4096,'geom' ORDER BY t.objectid) INTO result
    FROM (SELECT objectid, attributes, ST_AsMVTGeom(geom, env, 4096, 256) geom
          FROM point_fixture WHERE objectid <= sample_rows) AS t;
  ELSIF scale = 0 THEN
    SELECT ST_AsMVT(t,'layer',4096,'geom' ORDER BY t.objectid) INTO result
    FROM (SELECT objectid, ST_AsMVTGeom(geom, env, 4096, 256) geom
          FROM point_fixture WHERE objectid <= sample_rows) AS t;
  ELSE
    SELECT ST_AsMVT(t,'layer',4096,'geom' ORDER BY t.objectid) INTO result
    FROM (SELECT objectid,
          CASE WHEN ST_AsMVTGeom(geom,env,4096,256) IS NULL THEN NULL
               ELSE COALESCE(ST_AsMVTGeom(ST_SimplifyPreserveTopology(geom,tolerance),env,4096,256),
                             ST_AsMVTGeom(geom,env,4096,256)) END geom
          FROM point_fixture WHERE objectid <= sample_rows) AS t;
  END IF;
  RETURN result;
END;
$fn$;

-- Matched encoder wall time inside one session, including the typmod lookup on the candidate.
-- Each profile consumes the same first full and stripped encodes. Array lengths and hashes match in ../honua-output-20261204/point-tiles.sql.
DO $$
DECLARE profile text; started timestamptz; scales integer[]; n integer; b integer; typed boolean;
BEGIN
 FOREACH profile IN ARRAY ARRAY['prior','candidate','candidate','prior','candidate','prior','prior','candidate','prior','candidate','candidate','prior'] LOOP
   started := clock_timestamp();
   SELECT octet_length(pg_temp.point_tile(30000,1,true))+octet_length(pg_temp.point_tile(30000,0,false)) INTO b;
   IF profile='prior' THEN
      FOREACH n IN ARRAY ARRAY[4,8,16,32,64] LOOP
        SELECT b + octet_length(pg_temp.point_tile(30000,n,false)) INTO b;
      END LOOP;
   ELSE
      SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid WHERE a.attrelid=pg_catalog.to_regclass('pg_temp.point_fixture') AND a.attname='geom' AND c.relkind IN ('r','p') AND NOT a.attisdropped AND a.atttypid='geometry'::regtype AND a.atttypmod>=0 AND postgis_typmod_type(a.atttypmod)='Point') INTO typed;
      ASSERT typed;
   END IF;
   RAISE NOTICE 'tile_profile=% elapsed_ms=% total_encoded_bytes=%', profile, round(extract(epoch FROM clock_timestamp()-started)*1000,2), b;
 END LOOP;
END $$;
