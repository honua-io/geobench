#!/usr/bin/env bash
# Seed only the canonical source in a disposable GeoBench database. This is
# outside the request benchmark. Never use this path for arbitrary uploads.
set -euo pipefail

: "${PGURL:?missing benchmark database}"
file="${1:?missing shared GeoTIFF}"
layer="${2:?missing storage layer}"
digest=24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b
[[ $(sha256sum -- "$file" | cut -d ' ' -f 1) == "$digest" ]] || {
  echo 'ERROR: unexpected source for GeoBench raster seed' >&2
  exit 1
}

# COPY keeps the file out of argv. Check the actual bytes again before GDAL
# sees them. Each \gset requires exactly one row or aborts the transaction.
{
  cat <<'SQL'
BEGIN;
CREATE TEMP TABLE geobench_source (seq bigint GENERATED ALWAYS AS IDENTITY, chunk text) ON COMMIT DROP;
COPY geobench_source (chunk) FROM STDIN;
SQL
  base64 < "$file"
  cat <<'SQL'
\.
LOCK TABLE honua.raster_data IN SHARE ROW EXCLUSIVE MODE;
WITH source AS MATERIALIZED (
    SELECT decode(string_agg(chunk, '' ORDER BY seq), 'base64') AS payload FROM geobench_source
)
SELECT honua.insert_raster_data(:'layer'::integer, 'bench_raster',
           ST_FromGDALRaster(payload), 'GeoBench source SHA-256 ' || :'digest') AS raster
FROM source
WHERE current_database() = 'geobench' AND current_user = 'geobench'
  AND sha256(payload) = decode(:'digest', 'hex')
  AND NOT EXISTS (SELECT FROM honua.raster_data WHERE layer_id = :'layer'::integer)
\gset

-- Match the normal importer's band statistics and full-source footprint.
WITH band AS MATERIALIZED (
    SELECT ST_SummaryStatsAgg(rast, 1, TRUE) AS stats, count(*) AS blocks
    FROM honua.raster_blocks WHERE raster_data_id = :raster AND overview_factor = 1
)
INSERT INTO honua.raster_statistics (
    raster_data_id, band_number, min_value, max_value, mean_value, std_dev,
    valid_pixel_count, nodata_pixel_count)
SELECT :raster, 1, (stats).min, (stats).max, (stats).mean, (stats).stddev, (stats).count, 0
FROM band WHERE blocks = 435 AND (stats).count = 25920000
RETURNING raster_data_id AS stats_id
\gset

INSERT INTO honua.raster_footprints (raster_data_id, footprint, seamline, srid, updated_at)
SELECT id, convex_hull, convex_hull, srid, NOW()
FROM honua.raster_data WHERE id = :raster AND id = :stats_id
  AND srid = 4326 AND width = 7200 AND height = 3600
  AND scale_x = 0.05 AND scale_y = -0.05 AND skew_x = 0 AND skew_y = 0
  AND upper_left_x = -180 AND upper_left_y = 90
  AND band_count = 1 AND pixel_type = '16BUI' AND band_nodata[1] = 0
  AND NOT EXISTS (SELECT FROM honua.raster_tiles WHERE raster_data_id = :raster)
RETURNING raster_data_id AS verified
\gset
COMMIT;
SELECT :verified;
SQL
} | psql "$PGURL" -X -qAt -v ON_ERROR_STOP=1 -v layer="$layer" -v digest="$digest"
