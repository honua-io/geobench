#!/usr/bin/env bash
# Time a private seeded Honua deployment.
set -euo pipefail
umask 077
if [[ $# != 4 || ! -s $1/Honua.Hosting.dll || ! -s $2/Honua.Hosting.dll ]]; then
  echo "Usage: run.sh BASE_PUBLISH_DIR CANDIDATE_PUBLISH_DIR LOOPBACK_HTTP_PORT NEW_OUTPUT_DIR" >&2
  exit 2
fi
if [[ ! $3 =~ ^[1-9][0-9]{0,4}$ ]] || (( $3 > 65535 )); then
  echo "A free HTTP port between 1 and 65535 is required" >&2
  exit 2
fi
export HONUA_PORT=$3
PERF_PUBLISH=$(cd "$1" && pwd -P)
base=$PERF_PUBLISH
candidate=$(cd "$2" && pwd -P)
export PERF_PUBLISH
mkdir -- "$4"
s=$(cd -- "$4" && pwd -P)
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
r=$(cd -- "$here/../../.." && pwd -P)
cd -- "$r"
# shellcheck source=/dev/null
source "$here/../metadata-fixture.sh"
configure_metadata_fixture mask "$r" "$s"
for publish in "$base" "$candidate"; do
  (cd "$publish" && sha256sum Honua.Server.dll Honua.Postgres.dll Honua.Hosting.dll)
done > "$s/provenance"
(cd "$s" && sha256sum init.sql) >> "$s/provenance"
git rev-parse HEAD >> "$s/provenance"
start_metadata_fixture
netshoot=nicolaka/netshoot@sha256:7f08c4aff13ff61a35d30e30c5c1ea8396eac6ab4ce19fd02d5a4b3b5d0d09a2
db=$(docker compose --profile honua ps -q postgis-honua)
network=$(docker inspect --format '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{end}}' "$db")
tc() { docker run --rm --network "container:$db" --cap-add=NET_ADMIN --entrypoint tc "$netshoot" qdisc "$@"; }
pg -c "CREATE EXTENSION pg_stat_statements;
 INSERT INTO honua.rbac_field_mask_policies(policy_id,role,service,layer,attribute)
 VALUES(gen_random_uuid(),'field-crew','*','bench_points','population');"
for arm in base1 candidate1 candidate2 base2; do
  if [[ $arm == base* ]]; then PERF_PUBLISH=$base; else PERF_PUBLISH=$candidate; fi
  docker compose --profile honua up -d --force-recreate --no-deps --wait --wait-timeout 150 honua
  delays=(local delayed)
  modes=(fallback matched)
  if [[ $arm == *2 ]]; then delays=(delayed local); modes=(matched fallback); fi
  for delay in "${delays[@]}"; do
    if [[ $delay == delayed ]]; then tc replace dev eth0 root netem delay 8ms; fi
    tc show dev eth0 > "$s/$arm-$delay.qdisc"
    docker run --rm --network "$network" --entrypoint ping "$netshoot" -c 5 -i 0.2 postgis-honua > "$s/$arm-$delay.ping"
    for mode in "${modes[@]}"; do
      label="$arm-$delay-$mode"
      pg -c "DELETE FROM honua.rbac_field_mask_policies WHERE role='*' AND service='*' AND layer='bench_points' AND attribute='temperature';"
      if [[ $mode == matched ]]; then
        pg -c "INSERT INTO honua.rbac_field_mask_policies(policy_id,role,service,layer,attribute)
          VALUES(gen_random_uuid(),'*','*','bench_points','temperature');"
      fi
      python3 "$here/probe.py" warm "$s" "$label"
      pg -c 'SELECT pg_stat_statements_reset();' >/dev/null
      python3 "$here/probe.py" sample "$s" "$label"
      pg -c "COPY (SELECT calls, rows, query FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname='geobench') AND query NOT ILIKE '%pg_stat_statements%') TO STDOUT WITH (FORMAT CSV, HEADER TRUE);" > "$s/$label.csv"
    done
    if [[ $delay == delayed ]]; then tc del dev eth0 root; fi
  done
done
python3 "$here/probe.py" summarize "$s" > "$s/summary.json"
