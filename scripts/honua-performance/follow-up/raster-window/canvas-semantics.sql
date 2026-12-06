-- Both arms use the exact same input parser and differ only in their measured frame-canvas query.
CREATE FUNCTION pg_temp.canvas(source raster, grid raster) RETURNS raster LANGUAGE sql AS $$
    SELECT result.rast FROM (SELECT source AS rast, grid AS grid) AS i
    CROSS JOIN LATERAL (/* CANVAS */ AS rast) AS result
$$;
CREATE FUNCTION pg_temp.try_canvas(source raster, grid raster, OUT c raster, OUT error_state text) LANGUAGE plpgsql AS $$
BEGIN
    c := pg_temp.canvas(source,grid);
EXCEPTION WHEN OTHERS THEN
    error_state := SQLSTATE;
END;
$$;
CREATE FUNCTION pg_temp.frame(source raster, target raster) RETURNS raster LANGUAGE sql AS $$
    /* FRAME */
$$;
CREATE FUNCTION pg_temp.padded(source raster) RETURNS json LANGUAGE plpgsql AS $$
DECLARE f raster;
BEGIN
    f := pg_temp.frame(source, ST_MakeEmptyRaster(3,3,0,2,1,-1,0,0,4326));
    IF f IS NULL THEN RETURN NULL; END IF;
    RETURN json_build_object(
        'wkb_md5', md5(ST_AsBinary(f)), 'size', json_build_array(ST_Width(f),ST_Height(f)),
        'nodata', (SELECT json_agg(m.nodatavalue ORDER BY m.bandnum)
                   FROM ST_BandMetadata(f,ARRAY[]::int[]) m WHERE m.bandnum IS NOT NULL));
EXCEPTION WHEN OTHERS THEN
    RETURN json_build_object('sqlstate',SQLSTATE);
END;
$$;
CREATE FUNCTION pg_temp.malformed(bytes bytea, grid raster) RETURNS text LANGUAGE plpgsql AS $$
DECLARE parsed raster;
BEGIN
    parsed := ST_RastFromWKB(bytes);
    IF parsed IS NULL THEN RETURN 'parser-returned-null'; END IF;
    PERFORM pg_temp.canvas(parsed, grid);
    RETURN 'accepted';
EXCEPTION WHEN OTHERS THEN
    RETURN SQLSTATE;
END;
$$;
WITH grid AS (SELECT ST_MakeEmptyRaster(2,2,0,2,1,-1,0,0,4326) AS g),
fixtures(name, types, nodata) AS (VALUES
    ('zero-bands', ARRAY[]::text[], ARRAY[]::float8[]),
    ('single-null', ARRAY['8BUI'], ARRAY[NULL]::float8[]),
    ('single-zero', ARRAY['16BUI'], ARRAY[0.]::float8[]),
    ('mixed-types', ARRAY['8BUI','16BSI','32BF'], ARRAY[0.,-7.,'NaN']::float8[]),
    ('missing-first', ARRAY['64BF','8BUI'], ARRAY[NULL,255.]::float8[]),
    ('missing-last', ARRAY['16BSI','1BB'], ARRAY[-7.,NULL]::float8[]),
    ('missing-both', ARRAY['4BUI','32BF'], ARRAY[NULL,NULL]::float8[]),
    ('nan-bands', ARRAY['32BF','64BF'], ARRAY['NaN','NaN']::float8[]),
    ('same-nodata', ARRAY['16BSI','32BF'], ARRAY[5.,5.]::float8[])),
inputs(name,rast,g) AS (
    SELECT name, CASE WHEN cardinality(types)=0 THEN g ELSE ST_AddBand(g,ARRAY(
        SELECT ROW(NULL, types[n], 1., nodata[n])::addbandarg FROM generate_subscripts(types,1) n ORDER BY n)) END, g
    FROM fixtures CROSS JOIN grid
    UNION ALL SELECT 'null-raster', NULL::raster,g FROM grid
    UNION ALL SELECT 'zero-dimensions', ST_MakeEmptyRaster(0,0,0,2,1,-1,0,0,4326),g FROM grid
), canvases AS (SELECT name, c, error_state, pg_temp.padded(rast) AS padded_frame FROM inputs CROSS JOIN LATERAL pg_temp.try_canvas(rast,g))
SELECT row_to_json(t) FROM (
    SELECT name, ST_NumBands(c) AS bands, md5(ST_AsBinary(c)) AS wkb_md5,
           (SELECT json_agg(json_build_array(m.pixeltype,m.nodatavalue,ST_Value(c,m.bandnum,1,1,FALSE)) ORDER BY m.bandnum)
            FROM ST_BandMetadata(c,ARRAY[]::int[]) m WHERE m.bandnum IS NOT NULL) AS metadata_and_first_cell,
           padded_frame, error_state AS rejected FROM canvases
    UNION ALL SELECT name, NULL,NULL,NULL,NULL,pg_temp.malformed(bytes,g) FROM grid,
       (VALUES ('malformed-empty',decode('','hex')), ('malformed-truncated',decode('01000001','hex'))) b(name,bytes)
    ORDER BY name
) AS t;
