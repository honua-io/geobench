#!/usr/bin/env bash
# Time a private seeded Honua deployment.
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
# shellcheck source=/dev/null
source "$here/../../metadata-fixture.sh"
configure_metadata_fixture meta "$r" "$s"
sha256sum "$PERF_SEED" "$PERF_PUBLISH/Honua.Server.dll" "$PERF_PUBLISH/Honua.Postgres.dll" > "$s/provenance"
git rev-parse HEAD >> "$s/provenance"
start_metadata_fixture
docker compose --profile honua up -d --force-recreate --no-deps --wait --wait-timeout 150 honua
pg -c "CREATE EXTENSION pg_stat_statements;"
python3 "$here/probe.py" "$s" warmup
for label in idle equality1 prefix1 bbox1 bbox2 prefix2 equality2; do
  pg -c "SELECT pg_stat_statements_reset();" >/dev/null
  if [ "$label" = idle ]; then sleep 3; else python3 "$here/probe.py" "$s" "$label"; fi
  pg -c "COPY (SELECT calls,plans,total_plan_time,total_exec_time,rows,shared_blks_hit, query FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname='geobench') AND query NOT ILIKE '%pg_stat_statements%' ORDER BY calls DESC) TO STDOUT WITH (FORMAT CSV, HEADER TRUE);" >"$s/$label.csv"
done
python3 "$here/summarize.py" "$s" > "$s/summary.json"
