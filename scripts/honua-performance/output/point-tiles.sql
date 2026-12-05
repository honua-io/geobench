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
WITH encodes AS MATERIALIZED (
  SELECT sample_rows, stage, scale, pg_temp.point_tile(sample_rows,scale,stage=0) AS tile
  FROM (VALUES (10000),(30000)) f(sample_rows)
  CROSS JOIN (VALUES(0,1),(1,0),(2,4),(3,8),(4,16),(5,32),(6,64)) s(stage,scale)
)
SELECT sample_rows, stage, scale, octet_length(tile) AS bytes, encode(sha256(tile),'hex') AS sha256,
       octet_length(tile)<=131072 AS fits_128kib, octet_length(tile)<=512000 AS fits_default
FROM encodes ORDER BY sample_rows,stage;
