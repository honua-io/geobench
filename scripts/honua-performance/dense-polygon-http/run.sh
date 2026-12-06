#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 4 ]]; then
  echo "Usage: $0 BASELINE_PUBLISH CANDIDATE_PUBLISH RUNTIME_VOLUME NEW_OUTPUT_DIRECTORY" >&2
  exit 2
fi
baseline=$(realpath "$1")
candidate=$(realpath "$2")
export TILE_RUNTIME_VOLUME=$3
out=$(realpath -m "$4")
for publish in "$baseline" "$candidate"; do
  test -f "$publish/Honua.Server.dll"
done
mkdir "$out"
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../.." && pwd)
other="$root/scripts/honua-performance/tiles-outbox"
export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
export TILE_FIXTURE="$out/fixture.sql"
export TILE_BUDGET=512000
export HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
export PERF_PUBLISH="$baseline"
COMPOSE_PROJECT_NAME="gb-dense-mvt-$(date +%s)-$$"
export COMPOSE_PROJECT_NAME
export COMPOSE_FILE="$root/docker-compose.yml:$other/http-compose.yml:$here/postgis.yml"
export COMPOSE_PROFILES=honua
cat "$other/http-fixture.sql" "$root/scripts/honua-performance/follow-up/tiles/polygons.sql" > "$TILE_FIXTURE"
{
  sha256sum < "$baseline/Honua.Postgres.dll" | awk '{ print $1, "baseline/Honua.Postgres.dll" }'
  sha256sum < "$candidate/Honua.Postgres.dll" | awk '{ print $1, "candidate/Honua.Postgres.dll" }'
} > "$out/assembly-sha256.txt"
candidate_name="$COMPOSE_PROJECT_NAME-candidate"
db=
cleanup() {
  local status=$?
  if (( status != 0 )); then
    docker compose logs --no-color --tail=100 honua > "$out/baseline.log" 2>&1 || true
    docker logs --tail=100 "$candidate_name" > "$out/candidate.log" 2>&1 || true
    if [[ -n $db ]]; then
      docker exec "$db" psql -XAtq -U geobench -d geobench -c \
        "SELECT left(query,160), calls FROM pg_stat_statements WHERE query ILIKE '%ST_AsMVT%' ORDER BY calls DESC LIMIT 20" \
        > "$out/failed-statements.txt" 2>&1 || true
    fi
  fi
  docker rm -fv "$candidate_name" >/dev/null 2>&1 || true
  docker compose down -v >/dev/null
}
trap cleanup EXIT
docker compose up -d --wait --wait-timeout 300 honua
base_binding=$(docker compose port honua 8080)
db=$(docker compose ps -q postgis-honua)
# Install statement counters after the baseline has applied its historical migrations.
docker exec "$db" psql -XAtq -v ON_ERROR_STOP=1 -U geobench -d geobench -c 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements'
docker exec -i "$db" psql -XAtq -v ON_ERROR_STOP=1 -U geobench -d geobench < "$here/database.sql" > "$out/database.json"
docker compose exec -T honua /usr/share/dotnet/dotnet --list-runtimes > "$out/runtime.txt"
# Publish on one host only. The second host starts with the published catalog.
python3 "$here/probe.py" publish "http://localhost:${base_binding##*:}" "$out"
PERF_PUBLISH="$candidate" docker compose run -d --no-deps -p 127.0.0.1::8080 --name "$candidate_name" honua >/dev/null
cand_binding=$(docker port "$candidate_name" 8080/tcp)
python3 "$here/probe.py" measure "http://localhost:${base_binding##*:}" "http://localhost:${cand_binding##*:}" "$db" "$out"

python3 "$here/summarize.py" "$out" > "$out/summary.json"
