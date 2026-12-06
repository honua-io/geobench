#!/usr/bin/env bash
set -euo pipefail

if [[ "${GEOBENCH_RASTER_ENABLED:-0}" == 1 ]]; then
  # Honua discovers PostGIS raster support during its startup migrations.
  psql --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" \
    --set=ON_ERROR_STOP=1 --set=dbname="${POSTGRES_DB}" <<'SQL'
CREATE EXTENSION IF NOT EXISTS postgis_raster;
ALTER DATABASE :"dbname" SET postgis.gdal_enabled_drivers TO 'GTiff PNG JPEG';
SQL
fi
