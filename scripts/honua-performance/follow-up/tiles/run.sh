#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=${1:?Supply an empty output directory}
export TILE_PROBE_SHAPE=${2:-line}
export TILE_PROBE_MODE=${3:-all}
case $TILE_PROBE_MODE in
    all) shared_arms=(share_all share_retries) ;;
    geometry) shared_arms=(share_geometry_retries) ;;
    *) exit 2 ;;
esac
case $TILE_PROBE_SHAPE in
    line) fixture="$here/../../tiles-outbox/http-fixture.sql" ;;
    polygon) fixture="$here/polygons.sql" ;;
    *) exit 2 ;;
esac
export PYTHONDONTWRITEBYTECODE=1
mkdir -p "$out"
if [[ -n $(find "$out" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    echo "Supply a new or empty output directory: $out" >&2
    exit 2
fi
image=${POSTGIS_IMAGE:-postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6}
name="geobench-shared-tiles-$$"
cleanup() { docker rm -fv "$name" >/dev/null; }
docker run -d --name "$name" --network none --cpus=1 --memory=512m --memory-swap=512m \
    --tmpfs /var/lib/postgresql/data:rw,size=240m -e POSTGRES_HOST_AUTH_METHOD=trust "$image" \
    -c shared_buffers=48MB -c work_mem=4MB -c max_parallel_workers_per_gather=0 -c jit=off >/dev/null
trap cleanup EXIT
for ((i=0; i<120; i++)); do
    if docker exec "$name" sh -c '[ "$(cat /proc/1/comm)" = postgres ] && pg_isready -q -U postgres'; then
        break
    fi
    sleep 1
done
psql=(docker exec -i "$name" psql -X -q -v ON_ERROR_STOP=1 -U postgres)
"${psql[@]}" < "$fixture"
"${psql[@]}" -Atc 'SELECT version(),postgis_full_version()' > "$out/database.txt"
docker image inspect "$image" --format '{{json .RepoDigests}} {{.Id}}' >> "$out/database.txt"
python3 "$here/probe.py" setup | "${psql[@]}"
"${psql[@]}" -c "COPY (SELECT * FROM hashes ORDER BY step,arm) TO STDOUT CSV HEADER" > "$out/hashes.csv"
python3 "$here/probe.py" measure | "${psql[@]}"
"${psql[@]}" -c "COPY (SELECT * FROM results ORDER BY block, name, position) TO STDOUT CSV HEADER" > "$out/pairs.csv"

# Independent diagnostics, outside the timed blocks. Include only the current
# passes that production needs to reach the dense budget.
dense_step=$("${psql[@]}" -Atc "SELECT min(step) FROM hashes WHERE arm='current' AND bytes BETWEEN 1 AND 512000")
[[ $dense_step =~ ^[2-6]$ ]]
for ((step=0; step<=dense_step; step++)); do
    python3 "$here/inspect_plan.py" current "$step" | "${psql[@]}" -At > "$out/plan-current-$step.json"
done
for arm in "${shared_arms[@]}"; do
    python3 "$here/inspect_plan.py" "$arm" 512000 | "${psql[@]}" -At > "$out/plan-$arm.json"
done
for budget in 20000000 512000; do
    "${psql[@]}" -Atc "SELECT encode((current($budget)).tile,'hex')" | python3 "$here/inspect_plan.py" decode > "$out/decode-$budget.json"
done
python3 "$here/probe.py" small | "${psql[@]}"
"${psql[@]}" -c "COPY (SELECT * FROM results ORDER BY block,position) TO STDOUT CSV HEADER" > "$out/small-full.csv"
