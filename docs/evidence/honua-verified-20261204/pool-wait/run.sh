#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 5 ]]; then
  echo "Usage: $0 MANAGED_PUBLISH DOTNET_RUNTIME_VOLUME COMPILED_LISTENER HTTP_PORT NEW_OUTPUT_DIR" >&2
  exit 2
fi
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
root=$(cd -- "$here/../../../.." && pwd -P)
export PERF_PUBLISH PERF_RUNTIME_VOLUME=$2 PROBE_LISTENER HONUA_PORT=$4
PERF_PUBLISH=$(cd -- "$1" && pwd -P)
PROBE_LISTENER=$(cd -- "$3" && pwd -P)
[[ -s $PERF_PUBLISH/Honua.Server.dll && -s $PROBE_LISTENER/PoolWaitProbe.dll ]]
if ! [[ $HONUA_PORT =~ ^[1-9][0-9]{0,4}$ ]] || (( HONUA_PORT > 65535 )); then
  echo "HTTP port must be an integer from 1 to 65535" >&2
  exit 2
fi
mkdir -- "$5"
out=$(cd -- "$5" && pwd -P)
cd -- "$root"
export COMPOSE_DISABLE_ENV_FILE=1
unset COMPOSE_ENV_FILES COMPOSE_PROFILES HONUA_CONTAINER_USER PGURL PERF_ENTRYPOINT PERF_CONTENT_ROOT
unset HONUA_CONNECTION_NAME HONUA_SERVICE_NAME HONUA_COLLECTION_ID Database__ForceCustomPlanForPointViewports
export COMPOSE_FILE="$root/docker-compose.yml:$here/../compose-http.yml:$here/compose.yml"
COMPOSE_PROJECT_NAME="geobench-pool-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
export COMPOSE_PROJECT_NAME COMPOSE_PROFILES=honua
export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
export K6_IMAGE=grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755
export HONUA_MAX_CONCURRENT_QUERIES=4 HONUA_MAX_CONNECTION_POOL_SIZE=4 HONUA_MIN_CONNECTION_POOL_SIZE=2
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
export HONUA_STORAGE_PROFILE=source HONUA_URL="http://localhost:$HONUA_PORT" PERF_COUNT_POLICY=OmitWhenExpensive
export HONUA_ADMIN_PASSWORD
HONUA_ADMIN_PASSWORD="GeoBench-Admin-Key-$(python3 -c 'import secrets; print(secrets.token_hex(14))')"
export HONUA_API_KEY=$HONUA_ADMIN_PASSWORD PERF_SEED=$out/seed.sql PROBE_OUTPUT=$out/markers
mkdir "$PROBE_OUTPUT"
# A bind mount must be writable by the image's non-root UID. The parent is private.
chmod 700 "$out"
chmod 777 "$PROBE_OUTPUT"
python3 data/small/generate.py --count 100000 --output "$PERF_SEED"
printf '%s  %s\n' 152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276 "$PERF_SEED" | sha256sum --check
chmod 644 "$PERF_SEED"
{
  echo "$COMPOSE_PROJECT_NAME"
  git rev-parse HEAD
  sha256sum "$PERF_PUBLISH/Honua.Server.dll" "$PERF_PUBLISH/Honua.Postgres.dll" \
    "$PERF_PUBLISH/Npgsql.dll" "$PROBE_LISTENER/PoolWaitProbe.dll"
  docker compose version
} >"$out/provenance.txt"
trap 'docker compose down --volumes' EXIT
export PERF_ENTRYPOINT=/app/Honua.Server PERF_CONTENT_ROOT=/app
docker compose up -d --wait --wait-timeout 240 honua
# Keep the private database unexposed even on hosts that have their own psql.
# shellcheck disable=SC2317  # Called by the child Bash process.
psql() {
  shift
  docker compose exec -T postgis-honua psql -X -U geobench -d geobench "$@"
}
export -f psql
bash adapters/honua/setup.sh >"$out/setup.log" 2>&1
unset -f psql
unset PERF_ENTRYPOINT PERF_CONTENT_ROOT
mark() {
  local key=$1
  printf '%s\n' "$key" >"$PROBE_OUTPUT/new"
  mv "$PROBE_OUTPUT/new" "$PROBE_OUTPUT/marker"
  for _ in {1..100}; do
    if [[ -s $PROBE_OUTPUT/$key.csv ]]; then return; fi
    sleep 0.1
  done
  echo "Missing drained measurement for $key" >&2
  return 1
}
load() {
  local label=$1 rate=$2 seconds=$3
  docker run --rm --user "$(id -u):$(id -g)" --network "${COMPOSE_PROJECT_NAME}_default" \
    --cpus 1 --memory 512m -v "$root:/benchmark:ro" -v "$out:/evidence" \
    -e SERVER=honua -e HONUA_URL=http://honua:8080 -e RATE="$rate" -e DURATION="${seconds}s" \
    "$K6_IMAGE" run --quiet --summary-export "/evidence/$label.json" \
    /benchmark/docs/evidence/honua-admission-20261204/arrivals.js >"$out/$label.log" 2>&1
}
gate() {
  # Only export admission/connection numeric data. Do not persist auth material.
  curl -fsS --max-time 2 -H "X-API-Key: $HONUA_ADMIN_PASSWORD" \
    "$HONUA_URL/monitoring/metrics/connection-pool" |
    jq -ce '{timestamp,totalFailures,totalTimeouts,queryAdmission} | select(.queryAdmission != null)'
}
for arm in a4 b8 b8r a4r; do
  case "$arm" in a*) HONUA_MAX_CONNECTION_POOL_SIZE=4 ;; b*) HONUA_MAX_CONNECTION_POOL_SIZE=8 ;; esac
  # Each restarted listener begins without a previous process's closing marker.
  rm -f -- "$PROBE_OUTPUT/marker"
  docker compose up -d --force-recreate --no-deps --wait --wait-timeout 120 honua
  if [[ $arm == a4 ]]; then
    docker compose exec -T -e DOTNET_STARTUP_HOOKS= -e HONUA_POOL_PROBE_PATH= honua \
      /usr/share/dotnet/dotnet exec --runtimeconfig /candidate/Honua.Server.runtimeconfig.json \
      /listener/PoolWaitProbe.dll >"$out/positive.csv"
  fi
  load "$arm-warm" 160 5
  for rate in 160 320; do
    label=$arm-$rate
    mark "begin-$label"
    gate >"$out/$label-gate.ndjson"
    load "$label" "$rate" 12 &
    driver=$!
    while kill -0 "$driver" 2>/dev/null; do
      gate >>"$out/$label-gate.ndjson" || true
      sleep 1
    done
    wait "$driver"
    mark "end-$label"
    echo "$label complete"
  done
done
