#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: reproduce-http.sh BASE_PUBLISH PLANNER_PUBLISH CANDIDATE_PUBLISH RUNTIME_VOLUME HTTP_PORT NEW_OUTPUT_DIR

For the separate default/opt-in comparison at 10 and 100 clients:
  reproduce-http.sh --viewport-policy BASE_PUBLISH CONFIGURABLE_PUBLISH RUNTIME_VOLUME HTTP_PORT NEW_OUTPUT_DIR

For the same binary with its point-viewport setting off/on on both ID layouts:
  reproduce-http.sh --viewport-replay PUBLISH RUNTIME_VOLUME HTTP_PORT NEW_OUTPUT_DIR

Each publish is a framework-dependent Linux managed Honua publish directory.
Supply a Docker volume containing a matching dotnet executable, host/fxr and
shared/Microsoft.{NETCore,AspNetCore}.App runtime directories at its root.
Use a local Linux Docker daemon with a Unix socket, Compose supporting !override,
curl, jq, sha256sum and Python 3. The port must be free on 127.0.0.1.

A generated Compose project uses a new PostgreSQL volume and its own seed.
The output holds raw k6 exports, CPU snapshots, verified pages and normalized
tables. On the shared Honua dev host invoke this script under with-build-lock.
USAGE
}
if [[ ${1:-} == --help || ${1:-} == -h ]]; then usage; exit; fi
page_repeats=5
policy_replay=false
traffic_replay=false
if [[ ${1:-} == --viewport-replay ]]; then
  traffic_replay=true
  policy_replay=true
  shift
  [[ $# == 4 ]] || { usage >&2; exit 2; }
  set -- "$1" "$@"
elif [[ ${1:-} == --viewport-policy ]]; then
  policy_replay=true
  shift
  [[ $# == 5 ]] || { usage >&2; exit 2; }
else
  [[ $# == 6 ]] || { usage >&2; exit 2; }
fi
die() { echo "$*" >&2; exit 1; }
resolve_publish() {
  [[ -s $1/Honua.Server.dll ]] || die "Missing Honua.Server.dll under $1"
  (cd -- "$1" && pwd -P)
}
base=$(resolve_publish "$1")
shift
publishes=("$base")
if [[ $policy_replay == false ]]; then
  planner=$(resolve_publish "$1")
  publishes+=("$planner")
  shift
fi
candidate=$(resolve_publish "$1")
if [[ $candidate != "$base" ]]; then publishes+=("$candidate"); fi
export PERF_RUNTIME_VOLUME=$2 HONUA_PORT=$3
if [[ ! $HONUA_PORT =~ ^[1-9][0-9]{0,4}$ ]] || (( HONUA_PORT > 65535 )); then
  die "Provide an HTTP port from 1 to 65535"
fi
[[ -n $PERF_RUNTIME_VOLUME ]] || die "Provide the populated .NET runtime volume"
docker volume inspect "$PERF_RUNTIME_VOLUME" >/dev/null
mkdir -- "$4" || die "Choose a new output directory in an existing parent"
out=$(cd -- "$4" && pwd -P)
raw=$out/raw
mkdir "$raw" "$out/seed"
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
root=$(cd -- "$here/../../.." && pwd -P)
cd -- "$root"

# Prevent an unrelated local .env or tuning profile from changing these arms.
export COMPOSE_DISABLE_ENV_FILE=1
unset COMPOSE_ENV_FILES COMPOSE_PROFILES HONUA_CONTAINER_USER POSTGIS_LOG_MIN_DURATION_STATEMENT
unset HONUA_RESTART_ON_VERIFY_FAIL PERF_ENTRYPOINT PERF_CONTENT_ROOT
export COMPOSE_PATH_SEPARATOR=:
unset HONUA_ADMIN_PASSWORD HONUA_API_KEY HONUA_KEYRING_SECRET HONUA_CONNECTION_NAME HONUA_SERVICE_NAME
unset HONUA_COLLECTION_ID GEOBENCH_CORPUS GEOBENCH_TESTS HONUA_POINT_STYLE_COLOR HONUA_POINT_STYLE_RADIUS
unset HONUA_ADAPTIVE_ADMISSION_MIN_TARGET HONUA_ADAPTIVE_ADMISSION_MAX_TARGET HONUA_ADAPTIVE_ADMISSION_INITIAL_TARGET
unset HONUA_ADAPTIVE_ADMISSION_TARGET_DURATION_MS HONUA_ADAPTIVE_ADMISSION_UPDATE_INTERVAL_MS
unset PYTHONOPTIMIZE Database__ForceCustomPlanForPointViewports
export HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
export HONUA_STORAGE_PROFILE=source HONUA_URL="http://localhost:$HONUA_PORT"
export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
export K6_IMAGE=grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755
export PERF_SEED="$out/seed/init.sql" PERF_PUBLISH=$base PERF_COUNT_POLICY=OmitWhenExpensive
export COMPOSE_FILE="$root/docker-compose.yml:$here/compose-http.yml"
COMPOSE_PROJECT_NAME="geobench-http-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
export COMPOSE_PROJECT_NAME
compose=(docker compose --profile honua)
python3 data/small/generate.py --count 100000 --output "$PERF_SEED"
chmod 0644 "$PERF_SEED"
printf '%s  %s\n' 152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276 "$PERF_SEED" | sha256sum --check

{
  echo "project $COMPOSE_PROJECT_NAME"
  echo "host_port $HONUA_PORT"
  echo "runtime_volume $PERF_RUNTIME_VOLUME"
  echo "images $HONUA_IMAGE $POSTGIS_IMAGE $K6_IMAGE"
  git rev-parse HEAD
  docker compose version
  docker version --format '{{.Server.Version}} ({{.Server.Os}}/{{.Server.Arch}})'
  for dir in "${publishes[@]}"; do
    echo "publish $dir"
    (cd "$dir" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum)
  done
} >"$out/provenance.txt"

cleanup() { "${compose[@]}" down --volumes; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Publish the layer using the pinned image's native entry point as in the original run.
export PERF_ENTRYPOINT=/app/Honua.Server PERF_CONTENT_ROOT=/app
"${compose[@]}" up -d --wait --wait-timeout 240 honua
# Route the adapter's psql through the private network on every host.
# shellcheck disable=SC2317  # Called by the child Bash process.
psql() {
  shift
  docker compose --profile honua exec -T postgis-honua psql -X -U geobench -d geobench "$@"
}
export -f psql
bash adapters/honua/setup.sh >"$out/setup.log" 2>&1
unset -f psql
unset PERF_ENTRYPOINT PERF_CONTENT_ROOT
"${compose[@]}" exec -T honua /usr/share/dotnet/dotnet --list-runtimes >>"$out/provenance.txt"

cpu_snapshot() {
  local label=$1 moment=$2 service id
  for service in honua postgis-honua; do
    id=$("${compose[@]}" ps --quiet "$service")
    "$here/docker-cpu.sh" "$id" >"$raw/$label-$service-$moment"
  done
}

load_test() {
  local label=$1 levels=$2 workloads=$3 seconds=$4 warmup=$5
  cpu_snapshot "$label" before
  docker run --rm --user "$(id -u):$(id -g)" --network "${COMPOSE_PROJECT_NAME}_default" \
    --cpus 1 --memory 512m -v "$root/src/tests:/scripts:ro" -v "$raw:/out" \
    -e SERVER=honua -e CONCURRENT_LEVELS="$levels" -e CONCURRENT_WORKLOADS="$workloads" \
    -e CONCURRENT_DURATION="${seconds}s" -e CONCURRENT_WARMUP="${warmup}s" \
    "$K6_IMAGE" run --quiet --summary-trend-stats 'avg,med,p(95),p(99),max' \
    --summary-export "/out/$label.json" /scripts/concurrent.js >"$raw/$label.log" 2>&1
  cpu_snapshot "$label" after
}

run_arm() {
  local arm=$1 label=$2 fixture=$3 workload
  local id policy_value
  local -a flags=()
  echo "[$(date -u +%FT%TZ)] $label"
  case "$arm" in
    base) PERF_PUBLISH=$base ;;
    planner) PERF_PUBLISH=$planner ;;
    candidate) PERF_PUBLISH=$candidate ;;
  esac
  "${compose[@]}" up -d --force-recreate --no-deps --wait --wait-timeout 120 honua
  if [[ $policy_replay == true ]]; then
    id=$("${compose[@]}" ps --quiet honua)
    policy_value=$(docker inspect "$id" | jq -er '
      [.[0].Config.Env[] | select(startswith("Database__ForceCustomPlanForPointViewports="))
        | sub("^[^=]*="; "")] | if length == 0 then "unset" else .[] end')
    [[ $policy_value == "${Database__ForceCustomPlanForPointViewports:-unset}" ]] || die "Wrong viewport policy for $label"
    echo "$label Database__ForceCustomPlanForPointViewports=$policy_value" >>"$out/provenance.txt"
  fi
  [[ $fixture != clustered ]] || flags+=(--clustered-ids)
  [[ $PERF_COUNT_POLICY != Exact ]] || flags+=(--exact)
  python3 "$here/verify-pages.py" --url "$HONUA_URL/ogc/features/collections/1/items" \
    --fixture "$PERF_SEED" --repeats "$page_repeats" "${flags[@]}" --output "$raw/$label-pages.json"
  if [[ $fixture == mixed ]]; then
    load_test "$label" 1,10,50,100 bbox,equality,range,like 20 10
    if [[ $arm != planner ]]; then
      for workload in equality range like; do
        load_test "$label-$workload" 5 "$workload" 12 5
      done
    fi
  fi
}

geographic_ids() {
  "${compose[@]}" exec -T postgis-honua psql -X -v ON_ERROR_STOP=1 -U geobench -d geobench <<'SQL'
BEGIN;
UPDATE public.bench_points SET id = -id;
WITH ranks AS (
    SELECT id, row_number() OVER (ORDER BY ST_X(geom), ST_Y(geom), id DESC) AS new_id
    FROM public.bench_points
)
UPDATE public.bench_points AS p SET id = ranks.new_id FROM ranks WHERE p.id = ranks.id;
COMMIT;
VACUUM ANALYZE public.bench_points;
SQL
}

if [[ $traffic_replay == true ]]; then
  # Uses this private project, publication, policy verification and page oracle.
  # shellcheck source=/dev/null
  source "$here/../follow-up/viewport/http-replay.sh"
  exit
fi

if [[ $policy_replay == true ]]; then
  for label in base1 auto1 forced1 forced2 base2 auto2 auto3 forced3 base3; do
    unset Database__ForceCustomPlanForPointViewports
    arm=candidate
    case $label in
      base*) arm=base ;;
      forced*) export Database__ForceCustomPlanForPointViewports=true ;;
    esac
    run_arm "$arm" "$label" seed
    levels=(10 100)
    if [[ $label == *2 ]]; then levels=(100 10); fi
    for level in "${levels[@]}"; do
      load_test "$label-$level" "$level" bbox,equality,range,like 20 5
    done
    if [[ $label != forced* ]]; then
      load_test "$label-like" 5 like 12 5
    fi
  done
  python3 "$here/summarize-http.py" --viewport-policy "$raw" "$out/summary"
  exit
fi

for label in base1 candidate1 planner1 planner2 base2 candidate2 candidate3 planner3 base3; do
  run_arm "${label%[123]}" "$label" mixed
done
PERF_COUNT_POLICY=Exact run_arm base base-exact seed
PERF_COUNT_POLICY=Exact run_arm candidate candidate-exact seed

geographic_ids
run_arm candidate clustered-candidate clustered
run_arm base clustered-base clustered
PERF_COUNT_POLICY=Exact run_arm base clustered-base-exact clustered
PERF_COUNT_POLICY=Exact run_arm candidate clustered-candidate-exact clustered
for label in planner planner2 candidate2 base2 base3 planner3 candidate3; do
  run_arm "${label%[23]}" "clustered-$label" clustered
done

python3 "$here/summarize-http.py" "$raw" "$out/summary"
