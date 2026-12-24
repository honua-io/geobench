#!/usr/bin/env bash
# GeoBench: Isolated benchmark orchestrator.
#
# Runs each server in complete isolation: starts PostGIS + server + k6,
# runs all test categories, tears everything down, then moves to the next server.
# No shared database, no shared buffers, no cross-contamination.
#
# Usage:
#   ./scripts/run-benchmark.sh
#   RUNS=3 ./scripts/run-benchmark.sh
#   SERVERS="honua geoserver" ./scripts/run-benchmark.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
# Explicit feature modes use the oracle-backed campaign contract.
if [ -n "${BENCHMARK_MODE:-}" ]; then
  exec python3 "${SCRIPT_DIR}/run-feature-campaign.py" --mode "${BENCHMARK_MODE}" "$@"
fi
if [ "${GEOBENCH_CORPUS:-v1}" != "v1" ]; then
  echo "Standard benchmarks require GEOBENCH_CORPUS=v1. Use run-feature-campaign.py --corpus v2 for complex features." >&2
  exit 2
fi
TIMESTAMP="${RESULT_TIMESTAMP:-$(date +%Y%m%d-%H%M%S)}"
RESULTS_DIR="${PROJECT_DIR}/results/${TIMESTAMP}"
IFS=' ' read -r -a SERVERS <<< "${SERVERS:-honua geoserver qgis}"
# Fresh observations cannot certify measurements from a previous container.
if [[ " ${SERVERS[*]} " == *" geoserver "* ]] && {
  compgen -G "${RESULTS_DIR}/geoserver-*-run[0-9]*.json" >/dev/null ||
    compgen -G "${RESULTS_DIR}/geoserver-logging-*.json" >/dev/null
}; then
  echo "GeoServer logging verification needs a fresh result directory" >&2
  exit 2
fi
if [ -n "${TESTS:-}" ]; then
  IFS=' ' read -r -a TESTS <<< "${TESTS}"
else
  TESTS=("attribute-filter" "spatial-bbox" "concurrent")
fi
if [[ -n "${GEOBENCH_RASTER_GENERATOR_HOST:-}${GEOBENCH_RASTER_SUT_HOST:-}${GEOBENCH_RASTER_GENERATOR_CPUS:-}" ]]; then
  if [[ -z "${GEOBENCH_RASTER_GENERATOR_HOST:-}" || -z "${GEOBENCH_RASTER_SUT_HOST:-}" ]]; then
    echo "Isolated raster k6 needs both generator and SUT hosts" >&2
    exit 2
  fi
  if compgen -G "${RESULTS_DIR}/*-run[0-9]*.json" >/dev/null; then
    echo "Isolated raster measurements need a fresh result directory" >&2
    exit 2
  fi
  K6_IMAGE="$(python3 "${SCRIPT_DIR}/raster_remote_k6.py" image)"
  export K6_IMAGE
  for test in "${TESTS[@]}"; do
    case "${test}" in wcs|cog-export) ;; *) echo "Unsupported isolated raster suite: ${test}" >&2; exit 2 ;; esac
  done
  for server in "${SERVERS[@]}"; do
    case "${server}" in honua|geoserver) ;; *) echo "Unsupported isolated raster server: ${server}" >&2; exit 2 ;; esac
  done
fi
if [[ -n "${GEOBENCH_GENERATOR_HOST:-}${GEOBENCH_SUT_HOST:-}${GEOBENCH_GENERATOR_CPUS:-}" ]]; then
  if [[ -n "${GEOBENCH_RASTER_GENERATOR_HOST:-}" || -z "${GEOBENCH_GENERATOR_HOST:-}" || -z "${GEOBENCH_SUT_HOST:-}" ]]; then
    echo "Choose one isolated runner and supply both generator and SUT hosts" >&2
    exit 2
  fi
  if compgen -G "${RESULTS_DIR}/*-run[0-9]*.json" >/dev/null || [[ "${RESUME_EXISTING:-0}" != 0 ]]; then
    echo "Isolated measurements need a fresh result directory" >&2
    exit 2
  fi
  for test in "${TESTS[@]}"; do
    case "${test}" in wcs|cog-export) echo "Use the isolated raster runner for ${test}" >&2; exit 2 ;; esac
  done
  for server in "${SERVERS[@]}"; do
    case "${server}" in honua|geoserver) ;; *) echo "Unsupported isolated server: ${server}" >&2; exit 2 ;; esac
  done
  GEOBENCH_GENERATOR_METADATA="$(python3 "${SCRIPT_DIR}/benchmark_remote_k6.py" metadata)"
  export GEOBENCH_GENERATOR_METADATA
fi
RUNS="${RUNS:-5}"
export RASTER_WINDOW_MODE="${RASTER_WINDOW_MODE:-moving}"
case "${RASTER_WINDOW_MODE}" in
  moving|aligned) ;;
  *) echo "RASTER_WINDOW_MODE must be moving or aligned" >&2; exit 2 ;;
esac
AUDIT_SHAPES="${AUDIT_SHAPES:-1}"
DIAGNOSTICS="${DIAGNOSTICS:-0}"
DIAGNOSTICS_INTERVAL_SECONDS="${DIAGNOSTICS_INTERVAL_SECONDS:-2}"
RESUME_EXISTING="${RESUME_EXISTING:-0}"
CACHE_TIER_DEFAULT="${CACHE_TIER_DEFAULT:-${CACHE_TIER:-baseline}}"
# Remembered table totals are off in every baseline run. Export the choice so
# that a Compose .env file cannot differ from what the metadata records.
export HONUA_REUSE_TABLE_TOTALS="${HONUA_REUSE_TABLE_TOTALS:-false}"
case "${HONUA_REUSE_TABLE_TOTALS}" in
  false) ;;
  true) CACHE_TIER_DEFAULT="cache_assisted" ;;
  *) echo "HONUA_REUSE_TABLE_TOTALS must be true or false" >&2; exit 2 ;;
esac
# GeoServer counts the matches for every page, so Honua must as well. Any other
# policy is a diagnostic configuration whose Honua leads are never wins.
export HONUA_NUMBER_MATCHED_POLICY="${HONUA_NUMBER_MATCHED_POLICY:-Exact}"
export HONUA_WFS_NUMBER_MATCHED_POLICY="${HONUA_WFS_NUMBER_MATCHED_POLICY:-Exact}"
case "${HONUA_NUMBER_MATCHED_POLICY}/${HONUA_WFS_NUMBER_MATCHED_POLICY}" in
  Exact/Exact) ;;
  Exact/UnknownWhenExpensive|OmitWhenExpensive/Exact|OmitWhenExpensive/UnknownWhenExpensive)
    echo "Honua omits page totals: diagnostic configuration omitted_totals" >&2 ;;
  *) echo "HONUA_NUMBER_MATCHED_POLICY must be Exact or OmitWhenExpensive, HONUA_WFS_NUMBER_MATCHED_POLICY Exact or UnknownWhenExpensive" >&2; exit 2 ;;
esac
WMTS_CACHE_TIER="${WMTS_CACHE_TIER:-native_tile_delivery}"
WMTS_CACHE_POLICY="${WMTS_CACHE_POLICY:-warm}"
if [ "${GEOSERVER_GSR_ENABLED:-0}" = "1" ]; then
  export GEOSERVER_IMAGE="${GEOSERVER_IMAGE:-docker.osgeo.org/geoserver:3.0.x}"
fi

if [ "${DIAGNOSTICS}" = "1" ]; then
  export POSTGIS_LOG_MIN_DURATION_STATEMENT="${POSTGIS_LOG_MIN_DURATION_STATEMENT:-0}"
fi

mkdir -p "${RESULTS_DIR}"
chmod 777 "${RESULTS_DIR}"

echo "============================================"
echo "  GeoBench — Isolated Server Benchmarks"
echo "============================================"
echo ""
echo "  Results:    ${RESULTS_DIR}"
echo "  Servers:    ${SERVERS[*]}"
echo "  Tests:      ${TESTS[*]}"
echo "  Runs:       ${RUNS}"
echo "  Isolation:  each server gets its own PostGIS"
echo "  Audit:      response-shape samples ${AUDIT_SHAPES}"
echo "  Cache:      default=${CACHE_TIER_DEFAULT}; wmts=${WMTS_CACHE_TIER}"
echo "  Diagnostics:${DIAGNOSTICS}"
echo "  Resume:     ${RESUME_EXISTING}"
echo ""

cd "${PROJECT_DIR}"

if [[ -n "${GEOBENCH_POINT_FIXTURE_SHA256:-}" ]]; then
  actual=$(sha256sum data/small/init.sql)
  if [[ "${actual%% *}" != "$GEOBENCH_POINT_FIXTURE_SHA256" ]]; then
    echo "Point fixture differs from the pinned campaign data" >&2
    exit 1
  fi
  python3 -B scripts/point_counts.py data/small/init.sql src/tests
fi

GEOSERVER_EXTRA_JAVA_OPTS="$(python3 "${SCRIPT_DIR}/geoserver_options.py")"
export GEOSERVER_EXTRA_JAVA_OPTS

if [[ " ${SERVERS[*]} " == *" honua "* ]]; then
  COMPOSE_FILE="$(python3 "${SCRIPT_DIR}/honua_key_provider.py")"
  export COMPOSE_FILE
fi

case " ${TESTS[*]} " in
  *" wmts "*|*" mvt-tiles "*)
    export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}${COMPOSE_PATH_SEPARATOR:-:}config/docker-compose.tiles.yml"
    ;;
esac

# A resumed server starts in another container. A comparison therefore starts again for every server.
for result in "${RESULTS_DIR}"/*-run[0-9]*.json; do
  [[ -e "${result}" ]] || continue
  if [[ "${#SERVERS[@]}" -gt 1 || "${result##*/}" != "${SERVERS[0]}"-* ]]; then
    echo "${RESULTS_DIR} already holds measurements, and a comparison cannot resume. Choose another RESULT_TIMESTAMP" >&2
    exit 2
  fi
  if [[ "${RESUME_EXISTING}" != 1 ]]; then
    echo "${RESULTS_DIR} already holds measurements. Set RESUME_EXISTING=1 or choose another RESULT_TIMESTAMP" >&2
    exit 2
  fi
done

STACK_ACTIVE=0
DIAGNOSTICS_MONITOR_PID=""
DIAGNOSTICS_SENTINEL=""

compose_down_all() {
  docker compose \
    --profile honua \
    --profile geoserver \
    --profile qgis \
    down -v --remove-orphans
}

cleanup_k6_runs() {
  docker compose exec -T k6 sh -lc '
    pids=$(ps -ef | awk "/[k]6 run/ { print $2 }")
    if [ -z "$pids" ]; then
      exit 0
    fi

    kill $pids >/dev/null 2>&1 || true
    sleep 1

    pids=$(ps -ef | awk "/[k]6 run/ { print $2 }")
    if [ -n "$pids" ]; then
      kill -9 $pids >/dev/null 2>&1 || true
    fi
  ' >/dev/null 2>&1 || true
}

cleanup_stack() {
  stop_diagnostics_monitor >/dev/null 2>&1 || true
  cleanup_k6_runs
  if ! compose_down_all >/dev/null 2>&1; then
    echo "ERROR: could not reset benchmark stack" >&2
    return 1
  fi
  STACK_ACTIVE=0
}

require_fresh_honua_database() {
  # Compose can report a successful down while a volume is still in use.
  local database volumes
  database=$(docker compose --profile honua config --format json |
    jq -er '.volumes["pgdata-honua"].name | strings | select(length > 0)') || return 1
  volumes=$(docker volume ls --quiet) || return 1
  if grep -Fxq -- "$database" <<<"$volumes"; then
    echo "ERROR: benchmark reset left the Honua database volume in place" >&2
    return 1
  fi
}

teardown_stack() {
  local server="$1"
  stop_diagnostics_monitor >/dev/null 2>&1 || true
  cleanup_k6_runs
  docker compose --profile "${server}" down -v --remove-orphans 2>&1 | tail -3 | sed 's/^/  /'
  STACK_ACTIVE=0
}

diagnostics_dir_for_server() {
  echo "${RESULTS_DIR}/diagnostics/$1"
}

start_diagnostics_monitor() {
  local server="$1"

  if [ "${DIAGNOSTICS}" != "1" ]; then
    return 0
  fi

  local diag_dir
  diag_dir="$(diagnostics_dir_for_server "${server}")"
  mkdir -p "${diag_dir}"
  write_diagnostics_marker "${server}" "start" || true
  DIAGNOSTICS_SENTINEL="${diag_dir}/.monitor-running"
  touch "${DIAGNOSTICS_SENTINEL}"

  python3 "${SCRIPT_DIR}/diagnostics-monitor.py" \
    --server "${server}" \
    --output "${diag_dir}/runtime-monitor.ndjson" \
    --sentinel "${DIAGNOSTICS_SENTINEL}" \
    --interval "${DIAGNOSTICS_INTERVAL_SECONDS}" \
    --honua-url "http://localhost:${HONUA_PORT:-8081}" \
    --honua-api-key "${HONUA_ADMIN_PASSWORD:-GeoBench-Admin-Key-2026!}" &
  DIAGNOSTICS_MONITOR_PID="$!"
}

stop_diagnostics_monitor() {
  if [ "${DIAGNOSTICS}" = "1" ] && [ -n "${DIAGNOSTICS_SENTINEL}" ]; then
    local marker_server
    marker_server="$(basename "$(dirname "${DIAGNOSTICS_SENTINEL}")")"
    write_diagnostics_marker "${marker_server}" "end" || true
  fi

  if [ -n "${DIAGNOSTICS_SENTINEL}" ]; then
    rm -f "${DIAGNOSTICS_SENTINEL}"
  fi

  if [ -n "${DIAGNOSTICS_MONITOR_PID}" ]; then
    wait "${DIAGNOSTICS_MONITOR_PID}" 2>/dev/null || true
  fi

  DIAGNOSTICS_MONITOR_PID=""
  DIAGNOSTICS_SENTINEL=""
}

write_diagnostics_marker() {
  local server="$1"
  local marker="$2"

  if [ "${DIAGNOSTICS}" != "1" ]; then
    return 0
  fi

  docker compose --profile "${server}" exec -T "postgis-${server}" \
    psql -U geobench -d geobench -At \
    -c "select 'geobench_diagnostics_${marker}:$(date -Iseconds)';" >/dev/null 2>&1 || true
}

get_server_service() {
  case "$1" in
    qgis) echo "qgis-server" ;;
    *)    echo "$1" ;;
  esac
}

write_diagnostics_artifacts() {
  local server="$1"

  if [ "${DIAGNOSTICS}" != "1" ]; then
    return 0
  fi

  local diag_dir
  diag_dir="$(diagnostics_dir_for_server "${server}")"
  mkdir -p "${diag_dir}"

  local server_service
  server_service="$(get_server_service "${server}")"

  # Inspect before Compose removes the container, including servers that have exited.
  local container_id state
  container_id="$(docker compose --profile "${server}" ps --all --quiet "${server_service}")" || container_id=""
  if [ -n "${container_id}" ] && state="$(docker inspect --format \
    '{"status":{{json .State.Status}},"oom_killed":{{.State.OOMKilled}},"exit_code":{{.State.ExitCode}},"restart_count":{{.RestartCount}}}' "${container_id}")"; then
    printf '%s\n' "${state}" > "${diag_dir}/server-state.json"
  fi

  docker compose --profile "${server}" logs --no-color "${server_service}" > "${diag_dir}/server.log" 2>&1 || true
  docker compose --profile "${server}" logs --no-color "postgis-${server}" > "${diag_dir}/postgis.log" 2>&1 || true
  grep -E "duration: .*statement:" "${diag_dir}/postgis.log" > "${diag_dir}/sql-statements.log" 2>/dev/null || true

  if [ -f "${RESULTS_DIR}/${server}-response-shapes.json" ]; then
    cp "${RESULTS_DIR}/${server}-response-shapes.json" "${diag_dir}/output-shape.json"
  fi
}

result_file_successful() {
  local result_file="$1"

  if [ ! -f "${result_file}" ]; then
    return 1
  fi

  python3 "${SCRIPT_DIR}/k6_results.py" "${result_file}"

}

record_k6_exit_status() {
  python3 "${SCRIPT_DIR}/k6_results.py" --record-exit-status "$2" "$1"
}

cleanup_on_exit() {
  local status=$?

  if [ "${STACK_ACTIVE}" = "1" ] && [ "${status}" -ne 0 ]; then
    echo ""
    echo "Cleaning up benchmark stack after failure..."
    write_diagnostics_artifacts "${server}" || true
  fi

  cleanup_stack
  return "${status}"
}

trap cleanup_on_exit EXIT

build_k6_env_flags() {
  local flags=()
  local names=(
    GEOSERVICES_DIAG_DURATION
    GEOSERVICES_DIAG_WARMUP
    GEOSERVICES_DIAG_VARIANTS
    GEOSERVICES_DIAG_ID_FIELD
    GEOSERVICES_QUERY_DURATION
    GEOSERVICES_QUERY_WARMUP
    GEOSERVICES_EXPORT_DURATION
    GEOSERVICES_EXPORT_WARMUP
    GEOSERVICES_EXPORT_VUS
    GEOSERVICES_EXPORT_SCENARIOS
    GEOSERVICES_IDENTIFY_DURATION
    GEOSERVICES_IDENTIFY_WARMUP
    GEOSERVICES_IDENTIFY_VUS
    GEOSERVICES_IDENTIFY_SCENARIOS
    GEOSERVER_GSR_ENABLED
    GEOSERVER_GSR_LAYER_ID
    GEOSERVER_GSR_SERVICE
    GEOSERVER_GSR_URL
    HONUA_GSR_SERVICE_ID
    HONUA_GSR_LAYER_ID
    GEOSERVICES_QUERY_VUS
    GEOSERVICES_QUERY_SCENARIOS
    GEOSERVICES_QUERY_SALT_SMALL
    GEOSERVICES_QUERY_SALT_MEDIUM
    GEOSERVICES_QUERY_SALT_LARGE
    ATTRIBUTE_FILTER_DURATION
    ATTRIBUTE_FILTER_WARMUP
    ATTRIBUTE_FILTER_VUS
    ATTRIBUTE_FILTER_SCENARIOS
    SPATIAL_BBOX_DURATION
    SPATIAL_BBOX_WARMUP
    SPATIAL_BBOX_VUS
    SPATIAL_BBOX_SCENARIOS
    CONCURRENT_DURATION
    CONCURRENT_WARMUP
    CONCURRENT_LEVELS
    CONCURRENT_WORKLOADS
    PAGINATION_DURATION
    PAGINATION_WARMUP
    PAGINATION_VUS
    PAGINATION_SCENARIOS
    PAGINATION_SHALLOW_OFFSET
    PAGINATION_MEDIUM_OFFSET
    PAGINATION_DEEP_OFFSET
    LOG_FAILURES
    WFS_FILTERED_DURATION
    WFS_FILTERED_WARMUP
    WFS_FILTERED_VUS
    WFS_FILTERED_SCENARIOS
    WFS_GETFEATURE_DURATION
    WFS_GETFEATURE_WARMUP
    WFS_GETFEATURE_VUS
    WFS_GETFEATURE_SCENARIOS
    WMS_GETMAP_DURATION
    WMS_GETMAP_WARMUP
    WMS_GETMAP_VUS
    WMS_GETMAP_SCENARIOS
    WMS_GETFEATUREINFO_DURATION
    WMS_GETFEATUREINFO_WARMUP
    WMS_GETFEATUREINFO_VUS
    WMS_GETFEATUREINFO_SCENARIOS
    WMS_FILTERED_DURATION
    WMS_FILTERED_WARMUP
    WMS_FILTERED_VUS
    WMS_FILTERED_SCENARIOS
    WMS_FILTERED_ENCODING
    WMS_REPROJECTION_DURATION
    WMS_REPROJECTION_WARMUP
    WMS_REPROJECTION_VUS
    WMS_REPROJECTION_SCENARIOS
    WMTS_DURATION
    WMTS_WARMUP
    WMTS_VUS
    WMTS_SCENARIOS
    HONUA_WMTS_PATH
    HONUA_WMTS_LAYER
    HONUA_WMTS_TILE_MATRIX_SET
    HONUA_WMTS_TILE_MATRIX_PREFIX
    GEOSERVER_WMTS_LAYER
    GEOSERVER_WMTS_TILE_MATRIX_SET
    WCS_DURATION
    WCS_WARMUP
    WCS_VUS
    WCS_SCENARIOS
    RASTER_WINDOW_MODE
    RASTER_TIMEOUT_SECONDS
    WCS_FORMAT
    HONUA_SERVICE_NAME
    HONUA_WCS_PATH
    HONUA_WCS_COVERAGE
    HONUA_WCS_FORMAT
    GEOSERVER_WCS_COVERAGE
    WCS_COVERAGE
    MVT_DURATION
    MVT_WARMUP
    MVT_VUS
    MVT_SCENARIOS
    MVT_ACCEPT_ENCODING
    HONUA_MVT_MODE
    HONUA_MVT_LAYER_ID
    GEOSERVER_MVT_LAYER
    GEOSERVER_MVT_MODE
    GEOSERVICES_PBF_DURATION
    GEOSERVICES_PBF_WARMUP
    GEOSERVICES_PBF_VUS
    GEOSERVICES_PBF_SCENARIOS
    GEOSERVICES_PBF_ACCEPT_ENCODING
    GEOSERVICES_PBF_LARGE_LIMIT
    COG_EXPORT_DURATION
    COG_EXPORT_WARMUP
    COG_EXPORT_VUS
    COG_EXPORT_SCENARIOS
    COG_EXPORT_FORMAT
    HONUA_IMAGESERVER_ID
    HONUA_COG_SERVICE_ID
    MIXED_RW_DURATION
    MIXED_RW_WARMUP
    MIXED_RW_READER_VUS
    MIXED_RW_WRITER_VUS
    WRITE_PROTOCOL
    HONUA_WRITE_COLLECTION_ID
    HONUA_API_KEY
    AUTH_BEARER_TOKEN
    RBAC_RLS_DURATION
    RBAC_RLS_WARMUP
    RBAC_RLS_VUS
    RBAC_AUTH_HEADER
    RBAC_AUTH_PREFIX
    RBAC_READER_TOKEN
    RLS_ALLOWED_COUNTRY
    RLS_ALLOWED_CATEGORY
    MASKED_FIELDS
    RBAC_REQUIRE_UNAUTH_REJECT
    BBOX_TOLERANCE_DEG
  )

  # Exact turns on k6's strict response checks. They require an exact total from
  # every server but QGIS (see pointCollectionValidator in src/tests/helpers.js).
  case "${1:-}" in
    wfs-getfeature|wfs-filtered) names+=(HONUA_WFS_NUMBER_MATCHED_POLICY GEOBENCH_POINT_FIXTURE_SHA256) ;;
    attribute-filter|spatial-bbox|concurrent|pagination) names+=(HONUA_NUMBER_MATCHED_POLICY GEOBENCH_POINT_FIXTURE_SHA256) ;;
    wms-getfeatureinfo|geoservices-identify) names+=(GEOBENCH_POINT_FIXTURE_SHA256) ;;
  esac
  if [[ "${1:-}" == wms-* ]]; then
    names+=(
      HONUA_WMS_LAYER HONUA_WMS_PATH
      GEOSERVER_WMS_LAYER GEOSERVER_WMS_PATH
      QGIS_WMS_LAYER QGIS_WMS_PATH QGIS_MAP_PATH
    )
  fi

  for name in "${names[@]}"; do
    if [ -n "${!name:-}" ]; then
      flags+=(--env "${name}=${!name}")
    fi
  done

  if [ "${#flags[@]}" -eq 0 ]; then
    return 0
  fi

  printf '%s\n' "${flags[@]}"
}

echo "  Resetting any leftover benchmark stack..."
cleanup_stack

# Map server name to its k6 URL
get_server_url() {
  case "$1" in
    honua)     echo "http://honua:8080" ;;
    geoserver) echo "http://geoserver:8080" ;;
    qgis)      echo "http://qgis-server:80" ;;
  esac
}

# A Compose .env or override may publish a different port from the invoking
# shell. Resolve the live service before sending any adapter credentials.
bind_geoserver_url() {
  local bindings binding
  bindings="$(docker compose --profile geoserver port geoserver 8080)" || return 1
  while IFS= read -r binding; do
    if [[ "$binding" =~ ^(0\.0\.0\.0|127\.0\.0\.1):([1-9][0-9]{0,4})$ ]] &&
       (( BASH_REMATCH[2] <= 65535 )); then
      GEOSERVER_URL="http://127.0.0.1:${BASH_REMATCH[2]}"
      export GEOSERVER_URL
      return 0
    fi
  done <<< "$bindings"
  echo "ERROR: GeoServer has no published port accessible on IPv4 loopback" >&2
  return 1
}

get_server_probe_url() {
  case "$1" in
    honua)     echo "http://localhost:${HONUA_PORT:-8081}/healthz/live" ;;
    geoserver) echo "${GEOSERVER_URL}/geoserver/ogc/features/v1/collections" ;;
    qgis)      echo "http://localhost:${QGIS_PORT:-8083}/wfs3/collections" ;;
  esac
}

# Only a local k6 receives GEOSERVER_GSR_URL. An isolated generator uses the published port.
get_identify_base_url() {
  case "$1" in
    honua) echo "http://localhost:${HONUA_PORT:-8081}" ;;
    geoserver)
      if [[ -n "${GEOBENCH_GENERATOR_HOST:-}" ]]; then
        echo "${GEOSERVER_URL}"
      else
        echo "${GEOSERVER_GSR_URL:-${GEOSERVER_URL}}"
      fi ;;
  esac
}

get_pgurl() {
  echo "postgresql://geobench:geobench_pass@postgis-$1:5432/geobench"
}

supports_test_for_server() {
  python3 "${SCRIPT_DIR}/benchmark_config.py" supports "$1" "$2" "${GEOSERVER_GSR_ENABLED:-0}"
}

is_cache_sensitive_spatial_test() {
  case "$1" in
    spatial-bbox|concurrent|pagination|wfs-getfeature|wms-getmap|wms-reprojection|wms-getfeatureinfo|wms-filtered|wcs|cog-export|geoservices-query|geoservices-query-diagnostics|geoservices-export|geoservices-identify)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

validate_cache_policy() {
  case "${CACHE_TIER_DEFAULT}" in
    baseline|warm_service)
      return 0
      ;;
  esac

  local selected=()
  local test
  for test in "${TESTS[@]}"; do
    if is_cache_sensitive_spatial_test "${test}"; then
      selected+=("${test}")
    fi
  done

  if [ "${#selected[@]}" -eq 0 ]; then
    return 0
  fi

  if [ "${ALLOW_SPATIAL_CACHE_ASSISTED:-0}" = "1" ]; then
    echo "  WARNING: cache-assisted spatial/render track explicitly enabled for: ${selected[*]}"
    return 0
  fi

  echo "ERROR: CACHE_TIER_DEFAULT=${CACHE_TIER_DEFAULT} selected for high-cardinality spatial/render test(s): ${selected[*]}" >&2
  echo "Use the baseline default, or set ALLOW_SPATIAL_CACHE_ASSISTED=1 only for a separate cache-assisted track." >&2
  exit 1
}

server_has_exited() {
  [ -n "$(docker compose --profile "$1" ps --all --status exited --quiet "$(get_server_service "$1")")" ]
}

print_server_failure() {
  local service
  service="$(get_server_service "$1")"
  docker compose --profile "$1" ps --all "${service}" || true
  echo "  Last log lines of ${service}:"
  docker compose --profile "$1" logs --no-color --no-log-prefix --tail 60 "${service}" 2>&1 | sed 's/^/    /' || true
}

wait_for_server() {
  local server="$1"
  local max_wait=300
  local elapsed=0
  echo "  Waiting for ${server}..."
  while [ $elapsed -lt $max_wait ]; do
    if curl -fsS "$(get_server_probe_url "${server}")" >/dev/null 2>&1; then
      echo "  ${server} ready (${elapsed}s)"
      return 0
    fi
    if server_has_exited "${server}"; then
      break
    fi
    sleep 5
    elapsed=$((elapsed + 5))
  done
  echo "  ERROR: ${server} not ready after ${elapsed}s"
  print_server_failure "${server}"
  return 1
}

run_adapter() {
  local server="$1"
  local adapter="${PROJECT_DIR}/adapters/${server}/setup.sh"
  if [ ! -f "${adapter}" ]; then
    if [ "${server}" = geoserver ]; then
      echo "  Missing GeoServer setup adapter" >&2
      return 1
    fi
    echo "  No adapter for ${server}, skipping"
    return 0
  fi

  echo "  Running ${server} adapter..."
  # Adapters run on the host, through the published ports.
  case "${server}" in
    honua)
      # The adapter reads PostGIS with psql — run from host with mapped port
      local pg_host_port
      pg_host_port=$(docker compose --profile honua port postgis-honua 5432 2>/dev/null)
      pg_host_port="${pg_host_port%%$'\n'*}"
      pg_host_port="${pg_host_port##*:}"
      HONUA_URL="http://localhost:${HONUA_PORT:-8081}" \
      GEOBENCH_TESTS="${TESTS[*]}" \
      GEOBENCH_RASTER_RECEIPT_DIR="${RESULTS_DIR}" \
      HONUA_API_KEY="${HONUA_ADMIN_PASSWORD:-GeoBench-Admin-Key-2026!}" \
      PGURL="postgresql://geobench:geobench_pass@localhost:${pg_host_port}/geobench" \
      bash "${adapter}" 2>&1 | sed 's/^/    /'
      ;;
    geoserver)
      local wmts_cache_policy
      wmts_cache_policy="${WMTS_CACHE_POLICY:-warm}"
      GS_URL="${GEOSERVER_URL}" \
      GEOBENCH_TESTS="${TESTS[*]}" \
      WMTS_CACHE_POLICY="${wmts_cache_policy}" \
      bash "${adapter}" 2>&1 | sed 's/^/    /'
      ;;
    qgis)
      QGIS_URL="http://localhost:${QGIS_PORT:-8083}" \
      bash "${adapter}" 2>&1 | sed 's/^/    /'
      ;;
  esac
}

record_geoserver_logging() {
  GS_URL="${GEOSERVER_URL}" \
    python3 -B "${SCRIPT_DIR}/geoserver_logging.py" --output "${RESULTS_DIR}/geoserver-logging-$1.json"
}

run_response_shape_audit() {
  local server="$1"
  local audit_script="${SCRIPT_DIR}/response-shape-audit.py"
  local output_path="${RESULTS_DIR}/${server}-response-shapes.json"

  if [ "${AUDIT_SHAPES}" = "0" ]; then
    echo "  Response-shape audit disabled"
    return 0
  fi

  if [ ! -f "${audit_script}" ]; then
    echo "  No response-shape audit script found, skipping"
    return 0
  fi

  echo "  Capturing response-shape samples..."
  python3 "${audit_script}" \
    --server "${server}" \
    --tests "${TESTS[@]}" \
    --output "${output_path}" 2>&1 | sed 's/^/    /'
}

write_run_metadata() {
  local output_path="${RESULTS_DIR}/benchmark-metadata.json"

  GEOBENCH_SERVERS="${SERVERS[*]}" \
  GEOBENCH_TESTS="${TESTS[*]}" \
  GEOBENCH_RUNS="${RUNS}" \
  GEOBENCH_AUDIT_SHAPES="${AUDIT_SHAPES}" \
  GEOBENCH_CACHE_TIER_DEFAULT="${CACHE_TIER_DEFAULT}" \
  GEOBENCH_WMTS_CACHE_TIER="${WMTS_CACHE_TIER}" \
  GEOBENCH_WMTS_CACHE_POLICY="${WMTS_CACHE_POLICY}" \
  GEOBENCH_BBOX_TOLERANCE_DEG="${BBOX_TOLERANCE_DEG:-0.0001}" \
  GEOBENCH_ATTRIBUTE_FILTER_SCENARIOS="${ATTRIBUTE_FILTER_SCENARIOS:-equality,range,like}" \
  GEOBENCH_CONCURRENT_LEVELS="${CONCURRENT_LEVELS:-1,10,50,100}" \
  GEOBENCH_CONCURRENT_WORKLOADS="${CONCURRENT_WORKLOADS:-bbox,equality,range,like}" \
  GEOBENCH_HONUA_MAX_CONCURRENT_QUERIES="${HONUA_MAX_CONCURRENT_QUERIES:-6}" \
  GEOBENCH_HONUA_MAX_CONNECTION_POOL_SIZE="${HONUA_MAX_CONNECTION_POOL_SIZE:-6}" \
  GEOBENCH_HONUA_MIN_CONNECTION_POOL_SIZE="${HONUA_MIN_CONNECTION_POOL_SIZE:-3}" \
  GEOBENCH_HONUA_ADAPTIVE_ADMISSION_ENABLED="${HONUA_ADAPTIVE_ADMISSION_ENABLED:-false}" \
  GEOBENCH_HONUA_ADAPTIVE_ADMISSION_MIN_TARGET="${HONUA_ADAPTIVE_ADMISSION_MIN_TARGET:-3}" \
  GEOBENCH_HONUA_ADAPTIVE_ADMISSION_MAX_TARGET="${HONUA_ADAPTIVE_ADMISSION_MAX_TARGET:-6}" \
  GEOBENCH_HONUA_ADAPTIVE_ADMISSION_INITIAL_TARGET="${HONUA_ADAPTIVE_ADMISSION_INITIAL_TARGET:-6}" \
  GEOBENCH_HONUA_ADAPTIVE_ADMISSION_TARGET_DURATION_MS="${HONUA_ADAPTIVE_ADMISSION_TARGET_DURATION_MS:-100}" \
  GEOBENCH_HONUA_ADAPTIVE_ADMISSION_UPDATE_INTERVAL_MS="${HONUA_ADAPTIVE_ADMISSION_UPDATE_INTERVAL_MS:-1000}" \
  GEOBENCH_GEOSERVER_GSR_ENABLED="${GEOSERVER_GSR_ENABLED:-0}" \
  GEOBENCH_GEOSERVER_MAX_CONNECTIONS="${GEOSERVER_MAX_CONNECTIONS:-6}" \
  GEOBENCH_GEOSERVER_MIN_CONNECTIONS="${GEOSERVER_MIN_CONNECTIONS:-3}" \
  GEOBENCH_GEOSERVER_PREPARED_STATEMENTS="${GEOSERVER_PREPARED_STATEMENTS:-true}" \
  GEOBENCH_GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS="${GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS:-50}" \
  GEOBENCH_GEOSERVER_EXTRA_JAVA_OPTS="${GEOSERVER_EXTRA_JAVA_OPTS}" \
  GEOBENCH_HONUA_IMAGE="${HONUA_IMAGE:-ghcr.io/honua-io/honua-server:nightly-aot}" \
  GEOBENCH_GEOSERVER_IMAGE="${GEOSERVER_IMAGE:-docker.osgeo.org/geoserver:3.0.1}" \
  GEOBENCH_QGIS_IMAGE="${QGIS_IMAGE:-qgis/qgis-server:3.38}" \
  GEOBENCH_POSTGIS_IMAGE="${POSTGIS_IMAGE:-postgis/postgis:17-3.5}" \
  GEOBENCH_K6_IMAGE="${K6_IMAGE:-grafana/k6:0.54.0}" \
  python3 "${SCRIPT_DIR}/run_metadata.py" "${output_path}"
}

copy_system_cards() {
  local cards_dir="${RESULTS_DIR}/system-cards"
  mkdir -p "${cards_dir}"

  local server
  local card
  for server in "${SERVERS[@]}"; do
    case "${server}" in
      honua) card="${PROJECT_DIR}/system-cards/honua.json" ;;
      geoserver) card="${PROJECT_DIR}/system-cards/geoserver.json" ;;
      qgis) card="${PROJECT_DIR}/system-cards/qgis-server.json" ;;
      *) card="" ;;
    esac

    if [ -n "${card}" ] && [ -f "${card}" ]; then
      cp "${card}" "${cards_dir}/"
      if [ "${server}" = "honua" ] && [ "${HONUA_REUSE_TABLE_TOTALS}" = "true" ]; then
        sed -i 's/"tableTotalReuseEnabled": false/"tableTotalReuseEnabled": true/' "${cards_dir}/honua.json"
      fi
    else
      echo "WARNING: no system card found for ${server}" >&2
    fi
  done
}

# ─── Main loop: one server at a time, fully isolated ─────────────────

validate_cache_policy

TOTAL_TESTS=0
for server in "${SERVERS[@]}"; do
  for test in "${TESTS[@]}"; do
    if supports_test_for_server "${server}" "${test}"; then
      TOTAL_TESTS=$((TOTAL_TESTS + RUNS))
    fi
  done
done

if [ "${TOTAL_TESTS}" -eq 0 ]; then
  echo "ERROR: no supported server/test combinations selected" >&2
  exit 1
fi

case " ${TESTS[*]} " in
  *" wcs "*|*" cog-export "*)
    python3 "${SCRIPT_DIR}/prepare-raster-fixture.py" "${RESULTS_DIR}"
    export GEOBENCH_RASTER_PATH="${RESULTS_DIR}/bench_raster.tif"
    export GEOBENCH_RASTER_ENABLED=1
    ;;
esac

RESUMED_HONUA_IMAGE=""
if [[ " ${SERVERS[*]} " == *" honua "* ]]; then
  # Metadata is rewritten below. Keep results from another setting out of this run.
  RESUMED_HONUA_IMAGE="$(python3 "${SCRIPT_DIR}/table_total_evidence.py" check-resume \
    --results-dir "${RESULTS_DIR}" --reuse "${HONUA_REUSE_TABLE_TOTALS}")"
fi

write_run_metadata
copy_system_cards

CURRENT=0
FAILED_RUNS=0

for server in "${SERVERS[@]}"; do
  echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  echo "  SERVER: ${server}"
  echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

  # 1. Start this server's isolated stack
  echo "[1/4] Starting isolated stack (PostGIS + ${server} + k6)..."
  (
    if [ "${server}" = honua ]; then
      require_fresh_honua_database || exit 1
      GEOBENCH_AUDIT_CHAIN_KEY=$(head -c 32 /dev/urandom | base64) || exit 1
      export GEOBENCH_AUDIT_CHAIN_KEY
    fi
    docker compose --profile "${server}" up -d
  ) 2>&1 | tail -5 | sed 's/^/  /'
  STACK_ACTIVE=1
  if [ "${server}" = geoserver ]; then
    bind_geoserver_url
  fi
  wait_for_server "${server}"
  cleanup_k6_runs
  python3 "${SCRIPT_DIR}/capture-runtime.py" --server "${server}" \
    --output "${RESULTS_DIR}/${server}-runtime.json"

  # 2. Run adapter
  echo "[2/4] Setting up ${server}..."
  run_adapter "${server}"
  if [ "${server}" = geoserver ]; then
    record_geoserver_logging before
  fi
  if [ "${server}" = honua ] && [[ " ${TESTS[*]} " == *" wcs "* ]]; then
    HONUA_WCS_COVERAGE="$(jq -er '.wcs_coverage' "${RESULTS_DIR}/honua-raster-publication.json")"
    export HONUA_WCS_COVERAGE
  fi

  # 2b. Capture lightweight response shapes before timed load
  run_response_shape_audit "${server}"
  if [ "${server}" = honua ]; then
    HONUA_URL="http://localhost:${HONUA_PORT:-8081}" python3 "${SCRIPT_DIR}/table_total_evidence.py" probe \
      --results-dir "${RESULTS_DIR}" --resumed-image "${RESUMED_HONUA_IMAGE}"
  elif [[ " ${SERVERS[*]} " == *" honua "* ]]; then
    # The same requests, without tracing, so every server starts the load after equal traffic.
    python3 "${SCRIPT_DIR}/table_total_evidence.py" match-requests --server "${server}" --results-dir "${RESULTS_DIR}"
  fi
  if [[ " ${TESTS[*]} " == *" geoservices-identify "* ]] && supports_test_for_server "${server}" geoservices-identify; then
    python3 "${SCRIPT_DIR}/identify_tolerance.py" probe --server "${server}" --url "$(get_identify_base_url "${server}")" \
      --results-dir "${RESULTS_DIR}"
  fi
  start_diagnostics_monitor "${server}"

  # 3. Run benchmarks
  echo "[3/4] Running benchmarks..."
  for test in "${TESTS[@]}"; do
    if ! supports_test_for_server "${server}" "${test}"; then
      echo "  Skipping unsupported combination: ${server}/${test}"
      continue
    fi
    if [ "${test}" = geoservices-identify ]; then
      unsupported="$(python3 "${SCRIPT_DIR}/identify_tolerance.py" reason --server "${server}" --results-dir "${RESULTS_DIR}")"
      if [ -n "${unsupported}" ]; then
        echo "  Skipping ${server}/${test}: ${unsupported}"
        continue
      fi
    fi

    for run in $(seq 1 "${RUNS}"); do
      CURRENT=$((CURRENT + 1))
      LABEL="${server}/${test}/run-${run}"
      RESULT_FILE="${server}-${test}-run${run}.json"
      RESULT_PATH="/results/${TIMESTAMP}/${RESULT_FILE}"
      HOST_RESULT_PATH="${RESULTS_DIR}/${RESULT_FILE}"
      echo ""
      echo "  [${CURRENT}/${TOTAL_TESTS}] ${LABEL}"

      if [ "${RESUME_EXISTING}" = "1" ] && result_file_successful "${HOST_RESULT_PATH}"; then
        echo "    Existing successful result found, skipping"
        continue
      fi
      if ! python3 "${SCRIPT_DIR}/superseded_runs.py" --results-dir "${RESULTS_DIR}" \
        --server "${server}" --test "${test}" --run "${run}"; then
        FAILED_RUNS=$((FAILED_RUNS + 1))
        if [ "${CONTINUE_ON_K6_FAILURE:-0}" = "1" ]; then
          continue
        fi
        exit 1
      fi

      cleanup_k6_runs
      mapfile -t K6_ENV_FLAGS < <(build_k6_env_flags "${test}")
      RASTER_IO_PATH=""
      if [[ "${DIAGNOSTICS}" == 1 && ( "${test}" == wcs || "${test}" == cog-export ) ]]; then
        RASTER_IO_PATH="$(diagnostics_dir_for_server "${server}")/${test}-run${run}-io.json"
        python3 "${SCRIPT_DIR}/raster_db_io.py" start "${server}" "${RASTER_IO_PATH}"
      fi
      if [[ -n "${GEOBENCH_RASTER_GENERATOR_HOST:-}${GEOBENCH_GENERATOR_HOST:-}" ]]; then
        if [ "${server}" = geoserver ]; then
          published="${GEOSERVER_URL}"
        else
          published="$(docker compose --profile "${server}" port "${server}" 8080)"
          published="${published%%$'\n'*}"
        fi
        if [[ -n "${GEOBENCH_RASTER_GENERATOR_HOST:-}" ]]; then
          K6_COMMAND=(python3 "${SCRIPT_DIR}/raster_remote_k6.py" run --server "${server}" --suite "${test}"
            --run "${run}" --sut-port "${published##*:}" --output "${HOST_RESULT_PATH}")
        else
          K6_COMMAND=(python3 "${SCRIPT_DIR}/benchmark_remote_k6.py" run --server "${server}" --suite "${test}"
            --port "${published##*:}" --output "${HOST_RESULT_PATH}" -- "${K6_ENV_FLAGS[@]}")
        fi
      else
        K6_COMMAND=(docker compose --profile "${server}" exec -T k6 k6 run
          --summary-trend-stats "avg,min,med,max,p(90),p(95),p(99)"
          --summary-export "${RESULT_PATH}" --env "SERVER=${server}" "${K6_ENV_FLAGS[@]}"
          --tag "server=${server}" --tag "test=${test}" --tag "run=${run}" --quiet "/tests/${test}.js")
      fi
      if [[ "${server}/${test}" == geoserver/wms-getfeatureinfo ]]; then
        # Mark this invocation without enabling query tracing or changing k6.
        WMS_INFO_START="${EPOCHSECONDS:-$(date +%s || true)}"
      fi
      set +e
      "${K6_COMMAND[@]}" 2>&1 | tee "${HOST_RESULT_PATH%.json}.log" | grep -E 'checks|errors\b|http_reqs\b|http_req_duration\b|level=(error|warning)' | sed 's/^/    /'
      pipeline_status=("${PIPESTATUS[@]}")
      set -e
      k6_status=${pipeline_status[0]}
      if [[ -n "${RASTER_IO_PATH}" ]]; then
        python3 "${SCRIPT_DIR}/raster_db_io.py" finish "${server}" "${RASTER_IO_PATH}"
      fi

      if [[ "${pipeline_status[1]}" -ne 0 ]]; then
        echo "    ERROR: tee failed to capture ${HOST_RESULT_PATH%.json}.log" >&2
        exit 1
      fi
      if ! record_k6_exit_status "${HOST_RESULT_PATH}" "${k6_status}" || [ "${k6_status}" -ne 0 ]; then
        FAILED_RUNS=$((FAILED_RUNS + 1))
        echo "    ERROR: k6 exited with status ${k6_status}"
        if [[ "${server}/${test}" == geoserver/wms-getfeatureinfo ]]; then
          # Capture only categorical evidence before the failing stack disappears.
          python3 -B "${SCRIPT_DIR}/geoserver_wms_signals.py" --since "${WMS_INFO_START}" \
            --output "$(diagnostics_dir_for_server "${server}")/${test}-run${run}.signals.json" 2>/dev/null ||
            echo "    Warning: could not capture GetFeatureInfo failure signals" >&2
        fi
        if [ "${CONTINUE_ON_K6_FAILURE:-0}" = "1" ]; then
          echo "    Continuing because CONTINUE_ON_K6_FAILURE=1; result JSON is retained for diagnostics"
        else
          exit 1
        fi
      elif [[ -n "${GEOBENCH_GENERATOR_HOST:-}" ]]; then
        python3 "${SCRIPT_DIR}/benchmark_remote_k6.py" seal-log --output "${HOST_RESULT_PATH}"
      fi
    done
  done

  if [ "${server}" = geoserver ]; then
    record_geoserver_logging after
  fi

  # 4. Tear down completely — release all resources
  echo ""
  echo "[4/4] Tearing down ${server} stack..."
  stop_diagnostics_monitor
  write_diagnostics_artifacts "${server}"
  teardown_stack "${server}"
  echo ""
done

# ─── Generate report ─────────────────────────────────────────────────

echo "Generating report..."
python3 "${SCRIPT_DIR}/generate-report.py" \
  --results-dir "${RESULTS_DIR}" \
  --output "${RESULTS_DIR}/report.md" \
  --runs "${RUNS}" 2>&1

if [ -x "${SCRIPT_DIR}/audit-fairness.py" ]; then
  echo "Auditing fairness..."
  FAIRNESS_SERVERS="$(IFS=,; echo "${SERVERS[*]}")"
  FAIRNESS_ARGS=(
    --results-dir "${RESULTS_DIR}"
    --servers "${FAIRNESS_SERVERS}"
  )
  if [ "${STRICT_EQUAL_DB_BUDGET:-0}" = "1" ]; then
    FAIRNESS_ARGS+=(--strict-equal-db-budget)
  fi
  if [ "${STRICT_PAYLOAD_COMPARABLE:-0}" = "1" ]; then
    FAIRNESS_ARGS+=(--strict-payload-comparable)
  fi
  python3 "${SCRIPT_DIR}/audit-fairness.py" "${FAIRNESS_ARGS[@]}" 2>&1 || {
    status="$?"
    if [ "${STRICT_FAIRNESS:-0}" = "1" ]; then
      exit "${status}"
    fi
  }
fi

if [ "${DIAGNOSTICS}" = "1" ]; then
  python3 "${SCRIPT_DIR}/generate-diagnostics-summary.py" \
    --results-dir "${RESULTS_DIR}" 2>&1
fi

echo ""
echo "============================================"
echo "  Benchmark complete!"
echo "============================================"
echo ""
if [ -f "${RESULTS_DIR}/report.md" ]; then
  cat "${RESULTS_DIR}/report.md"
fi
echo ""
echo "Full results: ${RESULTS_DIR}/"

if [ "${FAILED_RUNS}" -gt 0 ]; then
  echo "ERROR: ${FAILED_RUNS} failed runs; artifacts retained for diagnosis, campaign is invalid." >&2
  exit 1
fi
