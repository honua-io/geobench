#!/usr/bin/env bash
# Shared private PostGIS and Honua setup. Call from the GeoBench repository root.

configure_metadata_fixture() {
  local project_kind=$1 repo_root=$2 output_dir=$3
  COMPOSE_PROJECT_NAME="geobench-$project_kind-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
  export COMPOSE_PROJECT_NAME COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
  export COMPOSE_FILE="$repo_root/docker-compose.yml:$repo_root/scripts/honua-performance/http-read/compose-http.yml:$repo_root/scripts/honua-performance/follow-up/metadata/trace.yml"
  unset COMPOSE_ENV_FILES COMPOSE_PROFILES HONUA_CONTAINER_USER POSTGIS_LOG_MIN_DURATION_STATEMENT
  unset HONUA_RESTART_ON_VERIFY_FAIL PERF_ENTRYPOINT PERF_CONTENT_ROOT
  unset HONUA_ADMIN_PASSWORD HONUA_API_KEY HONUA_KEYRING_SECRET HONUA_CONNECTION_NAME HONUA_SERVICE_NAME
  unset HONUA_COLLECTION_ID GEOBENCH_CORPUS GEOBENCH_TESTS HONUA_POINT_STYLE_COLOR HONUA_POINT_STYLE_RADIUS
  unset PGURL PYTHONOPTIMIZE Database__ForceCustomPlanForPointViewports
  export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
  export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
  export HONUA_URL="http://localhost:$HONUA_PORT" PERF_RUNTIME_VOLUME="$COMPOSE_PROJECT_NAME-runtime"
  export PERF_SEED="$output_dir/init.sql"
  export HONUA_STORAGE_PROFILE=source HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
  export PERF_COUNT_POLICY=OmitWhenExpensive HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
  python3 data/small/generate.py --count 100000 --output "$PERF_SEED"
  chmod 0644 "$PERF_SEED"
}

cleanup_metadata_fixture() {
  docker compose --profile honua down -v >> "${PERF_SEED%/*}/teardown.log" 2>&1
  docker volume rm "$PERF_RUNTIME_VOLUME" >> "${PERF_SEED%/*}/teardown.log" 2>&1
}

start_metadata_fixture() {
  trap cleanup_metadata_fixture EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  docker volume create "$PERF_RUNTIME_VOLUME" >/dev/null
  docker run --rm -v "$PERF_RUNTIME_VOLUME:/runtime" --entrypoint sh mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea -c 'cd /usr/share/dotnet && cp -a dotnet host shared /runtime/'
  export PERF_ENTRYPOINT=/app/Honua.Server PERF_CONTENT_ROOT=/app
  docker compose --profile honua up -d --wait --wait-timeout 240 honua
  # shellcheck disable=SC2317  # Called by the adapter in a child shell.
  psql() { shift; docker compose --profile honua exec -T postgis-honua psql -X -U geobench -d geobench "$@"; }
  export -f psql
  bash adapters/honua/setup.sh > "${PERF_SEED%/*}/setup.log" 2>&1
  unset -f psql
  unset PERF_ENTRYPOINT PERF_CONTENT_ROOT
}

pg() { docker compose --profile honua exec -T postgis-honua psql -X -qAt -v ON_ERROR_STOP=1 -U geobench -d geobench "$@"; }
