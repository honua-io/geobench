-- Captured GeoBench OGC Features page SQL, 2026-12-05. See README.md.
SELECT "id"::bigint AS objectid,
       ST_AsBinary(CASE WHEN COALESCE((ST_3DPerimeter("geom"::geometry) + ST_3DLength("geom"::geometry) + ST_XMin("geom"::geometry) + ST_XMax("geom"::geometry) + ST_YMin("geom"::geometry) + ST_YMax("geom"::geometry) + ST_ZMin("geom"::geometry) + ST_ZMax("geom"::geometry) + CASE ST_GeometryType("geom"::geometry) WHEN 'ST_Point' THEN ST_X("geom"::geometry) + ST_Y("geom"::geometry) + COALESCE(ST_Z("geom"::geometry), 0) + COALESCE(ST_M("geom"::geometry), 0) WHEN 'ST_MultiPoint' THEN ST_X(ST_Centroid("geom"::geometry)) + ST_Y(ST_Centroid("geom"::geometry)) ELSE 0 END) * 0, 0) = 0 THEN "geom"::geometry END) AS geometry,
       ((jsonb_build_object($1::text, "temperature", $2::text, "created_at", $3::text, "updated_at")) || CASE WHEN pg_catalog.pg_typeof("id") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($4::text, "id") END || CASE WHEN pg_catalog.pg_typeof("feature_name") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($5::text, "feature_name") END || CASE WHEN pg_catalog.pg_typeof("category") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($6::text, "category") END || CASE WHEN pg_catalog.pg_typeof("status") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($7::text, "status") END || CASE WHEN pg_catalog.pg_typeof("priority") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($8::text, "priority") END || CASE WHEN pg_catalog.pg_typeof("population") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($9::text, "population") END || CASE WHEN pg_catalog.pg_typeof("country_code") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($10::text, "country_code") END || CASE WHEN pg_catalog.pg_typeof("description") OPERATOR(pg_catalog.=) ANY (ARRAY[
    'pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype,
    'pg_catalog.bpchar'::pg_catalog.regtype,
    'pg_catalog.bool'::pg_catalog.regtype, 'pg_catalog.int2'::pg_catalog.regtype,
    'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype])
THEN '{}'::jsonb ELSE jsonb_build_object($11::text, "description") END) AS attributes, "id" AS __honua_native_attribute_0, "feature_name" AS __honua_native_attribute_1, "category" AS __honua_native_attribute_2, "status" AS __honua_native_attribute_3, "priority" AS __honua_native_attribute_4, "population" AS __honua_native_attribute_5, "country_code" AS __honua_native_attribute_6, "description" AS __honua_native_attribute_7 FROM (SELECT "id", "geom", "feature_name", "category", "status", "priority", "temperature", "population", "created_at", "updated_at", "country_code", "description", "id" AS "__honua_page_order_0" FROM "public"."bench_points" WHERE (ST_Intersects("geom"::geometry, ST_MakeEnvelope($12, $13, $14, $15, 4326))) ORDER BY "__honua_page_order_0" ASC LIMIT $16 OFFSET $17) AS page_source ORDER BY page_source."__honua_page_order_0" ASC
