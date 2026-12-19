#!/usr/bin/env bash
# GeoBench: Honua Server adapter (source and imported storage profiles).
# Creates a managed PostGIS connection, publishes the benchmark layer,
# imports source rows into Honua's feature store, adds benchmark-aligned indexes,
# and enables anonymous OGC access.
set -euo pipefail

HONUA_URL="${HONUA_URL:-http://honua:8080}"
API_KEY="${HONUA_API_KEY:-GeoBench-Admin-Key-2026!}"
HEADER_KEY="X-API-Key: ${API_KEY}"
PGURL="${PGURL:-postgresql://geobench:geobench_pass@postgis-honua:5432/geobench}"
CONNECTION_NAME="${HONUA_CONNECTION_NAME:-geobench-postgis}"
SERVICE_NAME="${HONUA_SERVICE_NAME:-default}"
COLLECTION_ID="${HONUA_COLLECTION_ID:-1}"
POINT_STYLE_COLOR="${HONUA_POINT_STYLE_COLOR:-#2D69A5}"
POINT_STYLE_RADIUS="${HONUA_POINT_STYLE_RADIUS:-3}"
case "${HONUA_STORAGE_PROFILE:-imported}" in
  source) storage_option='"storageMode": "source",' ;;
  imported) storage_option='' ;;
  *) echo "ERROR: unknown HONUA_STORAGE_PROFILE" >&2; exit 1 ;;
esac

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "ERROR: missing required command: $1" >&2
    exit 1
  fi
}

api() {
  local method="$1"
  local path="$2"
  local data="${3:-}"
  local url="${HONUA_URL}${path}"

  if [ -n "${data}" ]; then
    curl --fail-with-body -sS -X "${method}" "${url}" \
      -H "Content-Type: application/json" \
      -H "${HEADER_KEY}" \
      -d "${data}"
  else
    curl --fail-with-body -sS -X "${method}" "${url}" \
      -H "${HEADER_KEY}"
  fi
}

wait_for_admin() {
  local attempts=30
  local delay=2

  for _ in $(seq 1 "${attempts}"); do
    if curl -fsS "${HONUA_URL}/api/v1/admin/services" -H "${HEADER_KEY}" >/dev/null 2>&1; then
      return 0
    fi
    sleep "${delay}"
  done

  echo "ERROR: Honua admin API did not become ready" >&2
  return 1
}

find_connection_id() {
  api GET "/api/v1/admin/connections" \
    | jq -r --arg name "${CONNECTION_NAME}" '.data[]? | select(.name == $name) | .connectionId' \
    | head -n1
}

find_layer_id() {
  local connection_id="$1"
  local layer_name="${2:-bench_points}"
  api GET "/api/v1/admin/connections/${connection_id}/layers?serviceName=${SERVICE_NAME}" \
    | jq -r --arg name "${layer_name}" '.data | (if type == "array" then . else .items end) | .[]? | select(.layerName == $name) | (.storageLayerId // .layerId)' \
    | head -n1
}

resolve_published_layer_id() {
  local response="$1"
  local connection_id="$2"
  local layer_id job_id status
  layer_id="$(jq -r '.data.storageLayerId // .data.layerId // empty' <<<"${response}")"
  if [ -n "${layer_id}" ]; then
    echo "${layer_id}"
    return 0
  fi
  job_id="$(jq -r '.data.jobId // empty | @uri' <<<"${response}")"
  if [ -z "${job_id}" ]; then
    echo "ERROR: publish returned neither a layer ID nor a job ID" >&2
    return 1
  fi
  local polls=300
  if [ "${GEOBENCH_CORPUS:-v1}" = "v2" ]; then polls=600; fi
  for _ in $(seq 1 "${polls}"); do
    response="$(api GET "/api/v1/admin/connections/${connection_id}/layers/jobs/${job_id}")" || return 1
    status="$(jq -r '.data.status // empty' <<<"${response}")"
    case "${status}" in
      Completed)
        layer_id="$(jq -r '.data.storageLayerId // empty' <<<"${response}")"
        if [ -n "${layer_id}" ]; then
          echo "${layer_id}"
          return 0
        fi
        echo "ERROR: completed publication has no storage layer ID" >&2
        return 1 ;;
      Queued|Processing) sleep 2 ;;
      *) echo "ERROR: publication job did not complete (status=${status})" >&2; return 1 ;;
    esac
  done
  echo "ERROR: publication timed out after $((polls * 2)) seconds" >&2
  return 1
}

wait_for_public_items() {
  local attempts="${1:-10}"
  local delay="${2:-2}"
  local response=""

  for _ in $(seq 1 "${attempts}"); do
    response="$(
      curl -sf "${HONUA_URL}/ogc/features/collections/${COLLECTION_ID}/items?f=json&limit=1" \
        | jq -r '.features | length' 2>/dev/null || true
    )"

    if [ -n "${response}" ] && [ "${response}" != "0" ]; then
      echo "${response}"
      return 0
    fi

    sleep "${delay}"
  done

  echo "FAILED"
  return 1
}

require_cmd curl
require_cmd jq
if ! command -v psql >/dev/null 2>&1; then
  require_cmd docker
  # The orchestrator already provisions a PostgreSQL client in this container.
  psql() {
    shift # host PGURL; use the same isolated database through Compose
    docker compose --profile honua exec -T postgis-honua \
      psql -U geobench -d geobench "$@"
  }
fi

echo "=== Honua Server Adapter ==="
echo "Server: ${HONUA_URL}"
wait_for_admin

# Step 1: Create database connection
echo "[1/7] Creating PostGIS connection..."
CONNECTION_ID="$(find_connection_id || true)"
if [ -z "${CONNECTION_ID}" ]; then
  CONNECTION_ID="$(
    api POST "/api/v1/admin/connections" '{
      "name": "'"${CONNECTION_NAME}"'",
      "description": "GeoBench shared PostGIS database",
      "host": "postgis-honua",
      "port": 5432,
      "databaseName": "geobench",
      "username": "geobench",
      "password": "geobench_pass",
      "sslRequired": false,
      "sslMode": "Disable"
    }' | jq -r '.data.connectionId // .connectionId // empty'
  )"
fi

if [ -z "${CONNECTION_ID}" ]; then
  echo "ERROR: failed to create or locate Honua connection" >&2
  exit 1
fi

echo "  Connection ID: ${CONNECTION_ID}"

# Step 2: Discover tables
echo "[2/7] Discovering tables..."
api GET "/api/v1/admin/connections/${CONNECTION_ID}/tables" \
  | jq -r '.tables[]? | select(.schema == "public" and .table == "bench_points") | "\(.schema).\(.table) (\(.estimatedRows) rows est.)"'

# Step 3: Publish bench_points layer
echo "[3/7] Publishing bench_points layer..."
LAYER_ID="$(find_layer_id "${CONNECTION_ID}" || true)"
if [ -z "${LAYER_ID}" ]; then
  PUBLISH_RESPONSE="$(
    api POST "/api/v1/admin/connections/${CONNECTION_ID}/layers" '{
      "schema": "public",
      "table": "bench_points",
      "layerName": "bench_points",
      '"${storage_option}"'
      "description": "GeoBench 100K point dataset",
      "geometryColumn": "geom",
      "geometryType": "Point",
      "srid": 4326,
      "primaryKey": "id",
      "fields": [
        "id",
        "feature_name",
        "category",
        "status",
        "priority",
        "temperature",
        "population",
        "created_at",
        "updated_at",
        "country_code",
        "description"
      ],
      "serviceName": "'"${SERVICE_NAME}"'",
      "enabled": true
    }'
  )"
  LAYER_ID="$(resolve_published_layer_id "${PUBLISH_RESPONSE}" "${CONNECTION_ID}")"
fi

if [ -z "${LAYER_ID}" ]; then
  echo "ERROR: failed to publish or locate bench_points layer" >&2
  exit 1
fi

echo "  Layer ID: ${LAYER_ID}"

# Step 4: Apply explicit benchmark style
echo "[4/8] Applying benchmark point style..."
STYLE_PAYLOAD="$(
  jq -n \
    --argjson layerId "${LAYER_ID}" \
    --arg color "${POINT_STYLE_COLOR}" \
    --argjson radius "${POINT_STYLE_RADIUS}" \
    '{
      mapLibreStyle: {
        version: 8,
        name: "geobench-simple-point",
        sources: {
          ("layer-" + ($layerId | tostring)): {
            type: "vector",
            tiles: ["/tiles/" + ($layerId | tostring) + "/{z}/{x}/{y}.mvt"],
            minzoom: 0,
            maxzoom: 22
          }
        },
        layers: [
          {
            id: ("layer-" + ($layerId | tostring) + "-circle"),
            type: "circle",
            source: ("layer-" + ($layerId | tostring)),
            "source-layer": "layer",
            paint: {
              "circle-color": $color,
              "circle-radius": $radius,
              "circle-stroke-width": 0
            }
          }
        ]
      }
    }'
)"
api PUT "/api/v1/admin/metadata/layers/${LAYER_ID}/style" "${STYLE_PAYLOAD}" >/dev/null
echo "  Applied explicit default style: color=${POINT_STYLE_COLOR}, radius=${POINT_STYLE_RADIUS}"

# Only the imported profile runs this extra copy. Honua can also build a
# publication snapshot during setup, even for a source-backed layer.
if [ "${HONUA_STORAGE_PROFILE:-imported}" = "imported" ]; then
# Step 5: Populate features table
echo "[5/8] Populating features table from bench_points..."
psql "${PGURL}" -v ON_ERROR_STOP=1 -c "
  DELETE FROM public.features WHERE layer_id = ${LAYER_ID};
  INSERT INTO public.features (layer_id, geometry, attributes)
  SELECT
    ${LAYER_ID},
    geom,
    jsonb_build_object(
      'id', id,
      'feature_name', feature_name,
      'category', category,
      'status', status,
      'priority', priority,
      'temperature', temperature,
      'population', population,
      'created_at', created_at,
      'updated_at', updated_at,
      'country_code', country_code,
      'description', description
    )
  FROM public.bench_points;
" >/dev/null

IMPORT_COUNT="$(psql "${PGURL}" -t -A -c "SELECT count(*) FROM public.features WHERE layer_id = ${LAYER_ID};")"
echo "  Imported ${IMPORT_COUNT} features"

# Step 6: Add benchmark-aligned expression indexes
echo "[6/8] Creating benchmark expression indexes..."
psql "${PGURL}" -v ON_ERROR_STOP=1 -c "
  DROP INDEX IF EXISTS public.idx_features_layer_category_expr;
  DROP INDEX IF EXISTS public.idx_features_layer_temperature_expr;
  DROP INDEX IF EXISTS public.idx_features_layer_feature_name_expr;
  DROP INDEX IF EXISTS public.idx_features_layer_sort_id_expr;
  DROP INDEX IF EXISTS public.idx_features_geometry_ogc_items_expr;

  CREATE INDEX IF NOT EXISTS idx_features_layer_category_objectid_expr
    ON public.features (layer_id, (attributes->>'category'), objectid);
  CREATE INDEX IF NOT EXISTS idx_features_layer_temperature_objectid_expr
    ON public.features (
      layer_id,
      ((NULLIF(attributes->>'temperature', ''))::double precision),
      objectid
    );
  CREATE INDEX IF NOT EXISTS idx_features_layer_feature_name_objectid_expr
    ON public.features (
      layer_id,
      ((attributes->>'feature_name')) text_pattern_ops,
      objectid
    );
  CREATE INDEX IF NOT EXISTS idx_features_geometry_ogc_items_expr
    ON public.features
    USING gist ((ST_SetSRID(ST_GeomFromEWKB((geometry)::bytea), 4326)));
  ANALYZE public.features;
" >/dev/null
echo "  Indexed hot filter and spatial fields to match Honua's real OGC query shape"

fi

# Step 7: Enable anonymous access
echo "[7/8] Enabling anonymous access..."
api PUT "/api/v1/admin/services/${SERVICE_NAME}/access-policy" '{"allowAnonymous":true,"allowAnonymousWrite":false}' \
  | jq -r '.success // "failed"' 2>/dev/null || echo "  failed"
api POST "/api/v1/admin/cache/invalidate" '{"scope":"all"}' >/dev/null 2>&1 || true

# Publish complex geometry layers for feature-corpus-v2
if [ "${GEOBENCH_CORPUS:-v1}" = "v2" ]; then
  expected_id=1
  echo "Publishing complex geometry layers (parcels, roads, admin boundaries)..."
  for spec in \
    "bench_parcels:Polygon:area_sqm,assessed_value" \
    "bench_roads:LineString:length_m,speed_limit_kph" \
    "bench_admin_boundaries:MultiPolygon:area_sqkm,population"
  do
    IFS=':' read -r tbl gtype extra_fields <<< "${spec}"
    IFS=',' read -r f1 f2 <<< "${extra_fields}"
    expected_id=$((expected_id + 1))
    layer_id="$(find_layer_id "${CONNECTION_ID}" "${tbl}")"
    if [ -z "${layer_id}" ]; then
      response="$(api POST "/api/v1/admin/connections/${CONNECTION_ID}/layers" '{
      "schema": "public",
      "table": "'"${tbl}"'",
      "layerName": "'"${tbl}"'",
      '"${storage_option}"'
      "description": "GeoBench complex geometry layer ('"${tbl}"')",
      "geometryColumn": "geom",
      "geometryType": "'"${gtype}"'",
      "srid": 4326,
      "primaryKey": "id",
      "fields": [
        "id","feature_name","category","status","priority",
        "'"${f1}"'","'"${f2}"'","created_at","updated_at","country_code","description"
      ],
      "serviceName": "'"${SERVICE_NAME}"'",
      "enabled": true
    }')"
      layer_id="$(resolve_published_layer_id "${response}" "${CONNECTION_ID}")"
    fi
    if [ "${layer_id}" != "${expected_id}" ]; then
      echo "ERROR: ${tbl} was assigned layer ${layer_id}, expected ${expected_id}" >&2
      exit 1
    fi
  done
fi

# Both WCS and ImageServer use the raster imported into the first published layer.
case " ${GEOBENCH_TESTS:-} " in
  *" wcs "*|*" cog-export "*)
    raster_path="${GEOBENCH_RASTER_PATH:?Raster tracks require GEOBENCH_RASTER_PATH to point to the shared GeoTIFF}"
    raster_hash="$(sha256sum -- "${raster_path}" | cut -d ' ' -f 1)"
    description="GeoBench source SHA-256 ${raster_hash}"
    existing_rasters="$(psql "${PGURL}" -X -At -v ON_ERROR_STOP=1 \
      -v layer="${LAYER_ID}" -v description="${description}" <<'SQL'
SELECT CASE WHEN count(*) = 0 THEN 'empty'
            WHEN count(*) = 1 AND bool_and(name = 'bench_raster' AND description = :'description')
              THEN max(id)::text ELSE 'conflict' END
FROM honua.raster_data WHERE layer_id = :'layer'::integer;
SQL
)"
    case "${existing_rasters}" in
      empty)
        echo "  Importing bench_raster into layer ${LAYER_ID} (SHA-256 ${raster_hash})"
        if [[ "$raster_hash" == 24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b ]]; then
          echo "  Seeding the pinned 7200 x 3600 source using honua.insert_raster_data"
          raster_id="$(PGURL="$PGURL" bash "$(dirname "$0")/seed-bench-raster.sh" "$raster_path" "$LAYER_ID")"
        else
          # An explicit empty CSV list requests zero display-tile zoom levels.
          # A missing or whitespace-only form value activates Honua's default pyramid.
          result="$(curl --fail-with-body --show-error --silent -H "${HEADER_KEY}" \
            -F "file=@${raster_path};filename=bench_raster.tif;type=image/tiff" \
            --form-string "layerId=${LAYER_ID}" --form-string 'name=bench_raster' \
            --form-string "description=${description}" --form-string 'srid=4326' \
            --form-string 'tileZoomLevels=,' "${HONUA_URL}/api/v1/admin/import/raster")" || {
            echo "ERROR: Honua raster import failed: ${result}" >&2
            exit 1
          }
          jq -e --argjson layer "${LAYER_ID}" \
            '.success == true and .layerId == $layer and .rasterId > 0 and .srid == 4326
             and .width > 0 and .height > 0 and .bandCount == 1 and .tilesGenerated == 0' <<<"${result}" >/dev/null || {
            echo "ERROR: unexpected raster import result: ${result}" >&2
            exit 1
          }
          raster_id="$(jq -er '.rasterId' <<<"${result}")"
        fi
        ;;
      conflict) echo "ERROR: layer ${LAYER_ID} contains a different raster fixture" >&2; exit 1 ;;
      *) raster_id="${existing_rasters}"; echo "  Raster ${raster_id} already provisioned (SHA-256 ${raster_hash})" ;;
    esac
    display_tiles="$(psql "${PGURL}" -X -At -v ON_ERROR_STOP=1 -v raster="${raster_id}" <<'SQL'
SELECT count(*) FROM honua.raster_tiles WHERE raster_data_id = :'raster'::integer;
SQL
)"
    if [ "${display_tiles}" != "0" ]; then
      echo "ERROR: raster ${raster_id} has ${display_tiles} display tiles; source-only provisioning requires zero" >&2
      exit 1
    fi
    ;;
esac

# Step 8: Verify benchmark path
echo "[8/8] Verifying anonymous OGC items query..."
VERIFY="$(wait_for_public_items 5 2 || true)"

if [ "${VERIFY}" = "FAILED" ] && [ "${HONUA_RESTART_ON_VERIFY_FAIL:-1}" = "1" ] && command -v docker >/dev/null 2>&1; then
  echo "  OGC items path not visible yet; restarting Honua to refresh catalog state..."
  docker compose restart honua >/dev/null 2>&1 || true
  wait_for_admin
  api POST "/api/v1/admin/cache/invalidate" '{"scope":"all"}' >/dev/null 2>&1 || true
  VERIFY="$(wait_for_public_items 10 2 || true)"
fi

if [ "${VERIFY}" = "FAILED" ] || [ "${VERIFY}" = "0" ]; then
  echo "ERROR: OGC items query returned ${VERIFY} feature(s)" >&2
  exit 1
else
  echo "  OK: OGC items returned ${VERIFY} feature(s)"
fi

if [ -n "${raster_id:-}" ]; then
  publication_args=("${HONUA_URL}" "${SERVICE_NAME}" "${LAYER_ID}" "${raster_id}" "${raster_hash}")
  if [[ " ${GEOBENCH_TESTS:-} " == *" wcs "* ]]; then
    # A fresh service exposes vector protocols by default. Preserve them when adding raster access.
    protocols="$(api GET "/api/v1/admin/services/${SERVICE_NAME}/settings" \
      | jq -ce '.data.enabledProtocols | select(type == "array" and length > 0)
        | {enabledProtocols: (. + ["Wcs", "ImageServer"] | unique)}')"
    api PUT "/api/v1/admin/services/${SERVICE_NAME}/protocols" "${protocols}" \
      | jq -e '.success == true' >/dev/null
    api POST "/api/v1/admin/cache/invalidate" '{"scope":"all"}' >/dev/null
    publication_args+=(--wcs)
  fi
  if [ -n "${GEOBENCH_RASTER_RECEIPT_DIR:-}" ]; then
    publication_args+=(--output-dir "${GEOBENCH_RASTER_RECEIPT_DIR}")
  fi
  python3 "$(dirname "${BASH_SOURCE[0]}")/../../scripts/record-honua-raster-publication.py" "${publication_args[@]}"
fi

echo "=== Honua adapter complete ==="
