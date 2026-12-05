#!/usr/bin/env bash
# Time a private seeded Honua deployment. Invoke under the shared build/timing locks.
set -euo pipefail
umask 077
if [[ $# != 3 || ! -s $1/Honua.Server.dll || ! -s $1/Honua.Postgres.dll ]]; then
  echo "Usage: run.sh MANAGED_PUBLISH_DIR LOOPBACK_HTTP_PORT NEW_OUTPUT_DIR" >&2
  exit 2
fi
if [[ ! $2 =~ ^[1-9][0-9]{0,4}$ ]] || (( $2 > 65535 )); then
  echo "A free HTTP port between 1 and 65535 is required" >&2
  exit 2
fi
export HONUA_PORT=$2
PERF_PUBLISH=$(cd "$1" && pwd -P)
export PERF_PUBLISH
mkdir -- "$3"
s=$(cd -- "$3" && pwd -P)
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
r=$(cd -- "$here/../../../.." && pwd -P)
cd -- "$r"
COMPOSE_PROJECT_NAME="geobench-meta-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
export COMPOSE_PROJECT_NAME COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
export COMPOSE_FILE="$r/docker-compose.yml:$r/scripts/honua-performance/http-read/compose-http.yml:$here/trace.yml"
unset COMPOSE_ENV_FILES COMPOSE_PROFILES HONUA_CONTAINER_USER POSTGIS_LOG_MIN_DURATION_STATEMENT
unset HONUA_RESTART_ON_VERIFY_FAIL PERF_ENTRYPOINT PERF_CONTENT_ROOT
unset HONUA_ADMIN_PASSWORD HONUA_API_KEY HONUA_KEYRING_SECRET HONUA_CONNECTION_NAME HONUA_SERVICE_NAME
unset HONUA_COLLECTION_ID GEOBENCH_CORPUS GEOBENCH_TESTS HONUA_POINT_STYLE_COLOR HONUA_POINT_STYLE_RADIUS
unset PGURL PYTHONOPTIMIZE Database__ForceCustomPlanForPointViewports
export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
export HONUA_URL="http://localhost:$HONUA_PORT" PERF_RUNTIME_VOLUME="$COMPOSE_PROJECT_NAME-runtime"
export PERF_SEED="$s/init.sql"
export HONUA_STORAGE_PROFILE=source HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
export PERF_COUNT_POLICY=OmitWhenExpensive HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
python3 data/small/generate.py --count 100000 --output "$PERF_SEED"
chmod 0644 "$PERF_SEED"
sha256sum "$PERF_SEED" "$PERF_PUBLISH/Honua.Server.dll" "$PERF_PUBLISH/Honua.Postgres.dll" > "$s/provenance"
git rev-parse HEAD >> "$s/provenance"
cleanup() {
  docker compose --profile honua down -v >> "$s/teardown.log" 2>&1
  docker volume rm "$PERF_RUNTIME_VOLUME" >> "$s/teardown.log" 2>&1
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker volume create "$PERF_RUNTIME_VOLUME" >/dev/null
docker run --rm -v "$PERF_RUNTIME_VOLUME:/runtime" --entrypoint sh mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea -c 'cd /usr/share/dotnet && cp -a dotnet host shared /runtime/'
export PERF_ENTRYPOINT=/app/Honua.Server PERF_CONTENT_ROOT=/app
docker compose --profile honua up -d --wait --wait-timeout 240 honua
# shellcheck disable=SC2317  # Called by the adapter in a child shell.
psql() { shift; docker compose --profile honua exec -T postgis-honua psql -X -U geobench -d geobench "$@"; }
export -f psql
bash adapters/honua/setup.sh > "$s/setup.log" 2>&1
unset -f psql
unset PERF_ENTRYPOINT PERF_CONTENT_ROOT
docker compose --profile honua up -d --force-recreate --no-deps --wait --wait-timeout 150 honua
pg() { docker compose --profile honua exec -T postgis-honua psql -X -qAt -v ON_ERROR_STOP=1 -U geobench -d geobench "$@"; }
pg -c "CREATE EXTENSION pg_stat_statements;"
python3 "$here/probe.py" "$s" warmup
for label in idle equality1 prefix1 bbox1 bbox2 prefix2 equality2; do
  pg -c "SELECT pg_stat_statements_reset();" >/dev/null
  if [ "$label" = idle ]; then sleep 3; else python3 "$here/probe.py" "$s" "$label"; fi
  pg -c "COPY (SELECT calls,plans,total_plan_time,total_exec_time,rows,shared_blks_hit, query FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname='geobench') AND query NOT ILIKE '%pg_stat_statements%' ORDER BY calls DESC) TO STDOUT WITH (FORMAT CSV, HEADER TRUE);" >"$s/$label.csv"
done
python3 "$here/summarize.py" "$s" > "$s/summary.json"
