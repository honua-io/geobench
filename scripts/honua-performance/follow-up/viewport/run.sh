#!/usr/bin/env bash
# Run against the generated GeoBench seed.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
fixture=$(realpath "$1")
out=$(realpath -m "$2")
mkdir -p "$(dirname "$out")"
mkdir "$out"
image=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
variant=
case ${3:-prefix} in
  prefix) probe="$here/probe.py" ;;
  point-filter|point-filter-guarded)
    if [[ $3 == point-filter-guarded ]]; then variant=-guarded; fi
    probe="$here/point-filter.py"
    image=postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f ;;
  page-count|plan-history)
    probe="$here/$3.py"
    image=postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f ;;
  *) echo "expected prefix, point-filter, point-filter-guarded, page-count or plan-history" >&2; exit 2 ;;
esac
python3 "$probe" "generate$variant" "$out/benchmark.sql"
id=$(docker run --rm -d --network none --cpus 1 --memory 1g --shm-size 192m --tmpfs /var/lib/postgresql/data:rw,nosuid,size=550m -e POSTGRES_DB=original -e POSTGRES_USER=geobench -e POSTGRES_HOST_AUTH_METHOD=trust "$image")
trap 'docker stop -t 2 "$id" >/dev/null' EXIT
for _ in {1..80}; do
  if docker exec "$id" pg_isready -h 127.0.0.1 -U geobench -d original >/dev/null; then break; fi
  sleep 1
done
run_psql() { docker exec -i "$id" psql -X -q -U geobench -v ON_ERROR_STOP=1 "$@"; }
uptime > "$out/host-load.txt"
docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' >> "$out/host-load.txt"
sha256sum "$fixture" > "$out/environment.txt"
run_psql -d original -Atc "SELECT version(), postgis_full_version(), current_setting('shared_buffers'), current_setting('jit'), current_setting('work_mem')" >> "$out/environment.txt"
run_psql -d original < "$fixture" > "$out/load.log"
run_psql -d postgres -c 'CREATE DATABASE geographic TEMPLATE original'
run_psql -d geographic <<'SQL'
BEGIN;
UPDATE public.bench_points SET id=-id;
WITH ranks AS (SELECT id, row_number() OVER (ORDER BY ST_X(geom), ST_Y(geom), id DESC) AS new_id FROM public.bench_points)
UPDATE public.bench_points p SET id=ranks.new_id FROM ranks WHERE p.id=ranks.id;
COMMIT;
VACUUM ANALYZE public.bench_points;
SQL
for layout in original geographic; do
  run_psql -d "$layout" -Atc "SELECT current_database(), pg_relation_size('bench_points'),pg_total_relation_size('bench_points'),count(*) FROM bench_points" >> "$out/environment.txt"
  echo "Measuring $layout at $(date -Iseconds)"
  run_psql -d "$layout" -At < "$out/benchmark.sql" > "$out/$layout.ndjson"
  uptime >> "$out/host-load.txt"
done
if [[ ${3:-prefix} == prefix ]]; then
  python3 "$probe" generate-jit "$out/jit.sql"
  run_psql -d original -At < "$out/jit.sql" > "$out/jit.ndjson"
  python3 "$probe" summarize-jit "$out"
fi
docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' >> "$out/host-load.txt"
python3 "$probe" "summarize$variant" "$fixture" "$out"
