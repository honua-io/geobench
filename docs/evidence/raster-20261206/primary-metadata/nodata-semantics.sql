WITH empty_grid AS (
    SELECT ST_MakeEmptyRaster(2, 2, 0, 2, 1, -1, 0, 0, 4326) AS rast
), fixtures(name, vals) AS (
    VALUES ('no-bands', ARRAY[]::float8[]),
           ('single-null', ARRAY[NULL]::float8[]),
           ('single-value', ARRAY[-1]::float8[]),
           ('same-null', ARRAY[NULL,NULL]::float8[]),
           ('same-value', ARRAY[42,42]::float8[]),
           ('same-nan', ARRAY['NaN','NaN']::float8[]),
           ('mixed-value', ARRAY[-1,42]::float8[]),
           ('mixed-null-first', ARRAY[NULL,42]::float8[]),
           ('mixed-null-second', ARRAY[42,NULL]::float8[]),
           ('mixed-nan', ARRAY['NaN',42]::float8[]),
           ('differing-last', ARRAY[42,42,13]::float8[])
), rasters AS (
    SELECT name, vals,
           CASE WHEN cardinality(vals) = 0 THEN rast ELSE
               ST_AddBand(rast, ARRAY(
                   SELECT ROW(NULL, '64BF', 0, val)::addbandarg
                   FROM unnest(vals) WITH ORDINALITY AS u(val, ord) ORDER BY ord)) END AS rast
    FROM fixtures CROSS JOIN empty_grid
), oracle AS (
    SELECT name, rasters.vals,
           ST_BandNoDataValue(rast, 1) AS first_value,
           (SELECT bool_and(ST_BandNoDataValue(rast, band) IS NOT DISTINCT FROM ST_BandNoDataValue(rast, 1))
            FROM generate_series(1, ST_NumBands(rast)) band) AS is_uniform,
           allbands.vals AS metadata_values,
           (SELECT bool_and(val IS NOT DISTINCT FROM allbands.vals[1])
            FROM unnest(allbands.vals) val) AS metadata_uniform,
           CASE WHEN ST_NumBands(rast)=1 THEN TRUE ELSE
               (SELECT bool_and(ST_BandNoDataValue(rast, band) IS NOT DISTINCT FROM ST_BandNoDataValue(rast, 1))
                FROM generate_series(1, ST_NumBands(rast)) band) END AS single_uniform
    FROM rasters CROSS JOIN LATERAL (
        SELECT array_agg(m.nodatavalue ORDER BY m.bandnum) FILTER (WHERE m.bandnum IS NOT NULL) AS vals
        FROM ST_BandMetadata(rast, ARRAY[]::integer[]) m
    ) allbands
)
SELECT name, cardinality(vals) AS bands, first_value, is_uniform,
       (metadata_values[1] IS NOT DISTINCT FROM first_value
        AND metadata_uniform IS NOT DISTINCT FROM is_uniform) AS allband_matches,
       single_uniform IS NOT DISTINCT FROM is_uniform AS single_matches
FROM oracle ORDER BY name;
