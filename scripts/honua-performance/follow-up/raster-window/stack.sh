#!/usr/bin/env bash
# Start the two exact Honua revisions on an isolated, read-only benchmark fixture.
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
repo=$(cd -- "$here/../../../.." && pwd -P)
cd "$repo"
: "${COMPOSE_PROJECT_NAME:?use a unique gb-wcs- project name}" "${RASTER_STATE:?private state directory}"
[[ $COMPOSE_PROJECT_NAME =~ ^gb-wcs-[a-z0-9-]+$ ]]
export COMPOSE_FILE="$repo/docker-compose.yml:$here/compose.yml" COMPOSE_DISABLE_ENV_FILE=1
export POSTGIS_IMAGE=postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f
export HONUA_IMAGE="${RASTER_BASE_IMAGE:?required}" HONUA_PORT="${HONUA_PORT:-38681}" RASTER_DB_PORT="${RASTER_DB_PORT:-38682}"
export HONUA_URL="http://localhost:$HONUA_PORT" PGURL="postgresql://geobench:geobench_pass@localhost:$RASTER_DB_PORT/geobench"
export GEOBENCH_RASTER_ENABLED=1 HONUA_STORAGE_PROFILE=source HONUA_COLLECTION_ID=1 GEOBENCH_TESTS=wcs
export HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
dc() { docker compose --profile honua "$@"; }
candidate_name="$COMPOSE_PROJECT_NAME-candidate"
case ${1:-} in
  up)
    mkdir -p "$RASTER_STATE"
    python3 data/small/generate.py
    : "${GEOBENCH_RASTER_PATH:?absolute path of the deterministic source GeoTIFF}"
    [[ $(sha256sum -- "$GEOBENCH_RASTER_PATH" | cut -d' ' -f1) == 24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b ]]
    dc up -d --wait --wait-timeout 240 postgis-honua
    dc exec -T postgis-honua apk add 'gdal-driver-png=3.13.3-r0' 'gdal-driver-jpeg=3.13.3-r0'
    dc exec -T postgis-honua psql -U geobench -d geobench -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements'
    dc up -d --wait --wait-timeout 240 honua
    # Keep the native raster and its index blocks. The WCS track does not read presentation tiles.
    if rg -q -- "--form-string 'tileZoomLevels=,'" adapters/honua/setup.sh; then
      bash adapters/honua/setup.sh
    else
      rg -q -- "--form-string 'tileZoomLevels=0'" adapters/honua/setup.sh
      sed "s/--form-string 'tileZoomLevels=0'/--form-string 'tileZoomLevels=,'/" adapters/honua/setup.sh > "$RASTER_STATE/setup-adapter.sh"
      bash "$RASTER_STATE/setup-adapter.sh"
    fi
    dc exec -T postgis-honua psql -XqAt -v ON_ERROR_STOP=1 -U geobench -d geobench < "$here/fixture.sql" > "$RASTER_STATE/fixture.json"
    jq -e '.rasters|length == 1' "$RASTER_STATE/fixture.json" >/dev/null
    jq -e '.blocks_by_factor["1"] == 435 and .presentation_tiles_by_zoom == {}' "$RASTER_STATE/fixture.json" >/dev/null
    ;;
  candidate)
    HONUA_IMAGE=${RASTER_CANDIDATE_IMAGE:?required} dc run -d --no-deps --name "$candidate_name" -p "127.0.0.1:${RASTER_CANDIDATE_PORT:-38683}:8080" honua
    for _ in {1..120}; do
      health=$(docker inspect --format '{{.State.Health.Status}}' "$candidate_name")
      [[ $health == healthy ]] && exit 0
      [[ $health == starting ]] || exit 1
      sleep 2
    done
    exit 1
    ;;
  down)
    if docker inspect "$candidate_name" >/dev/null 2>&1; then
      [[ $(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$candidate_name") == "$COMPOSE_PROJECT_NAME" ]]
      docker rm -f "$candidate_name" >/dev/null
    fi
    dc down --volumes
    ;;
  *) echo 'Usage: stack.sh up|candidate|down' >&2; exit 2 ;;
esac
