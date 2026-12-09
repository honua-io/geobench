#!/usr/bin/env bash
# Diagnostic Honua-vs-GeoServer feature comparison with a disposable KMS emulator.
# usage: run.sh HONUA_IMAGE_ID OUTPUT_DIR HONUA_PROFILE [campaign args...]
# env: VERSIONS ("3.0.2 3.0.1"), GEOSERVER_301_IMAGE, GEOSERVER_302_IMAGE, TEST_KMS_SCRIPT
#      (Honua's scripts/ci/start-test-kms.sh), MODE (diagnostic), SERVERS ("honua geoserver")
#      SCENARIOS (bbox-small,bbox-medium,equality,mixed:vus:10; any ID also takes :vus:N)
set -euo pipefail
honua=$1; destination=$2; profile=$3; shift 3
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
cd "$root"
: "${TEST_KMS_SCRIPT:?path to Honua scripts/ci/start-test-kms.sh}"
: "${GEOSERVER_301_IMAGE:?}" "${GEOSERVER_302_IMAGE:?}"
printf '%s  data/small/init.sql\n' 152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276 | sha256sum -c - >/dev/null
mkdir -p "$destination"
private=$(mktemp -d)
network="gb-feature-quiet-${private##*.}"; network=${network,,}
cleanup() {
  if [[ -s "$private/id" ]]; then docker rm -f "$(cat "$private/id")" >/dev/null; fi
  docker network rm "$network" >/dev/null || true
  rm -rf "$private"
}
docker network create "$network" >/dev/null
trap cleanup EXIT
(umask 077; HONUA_TEST_KMS_ID_FILE="$private/id" bash "$TEST_KMS_SCRIPT" "$network-kms" "$network" > "$private/env")
host_state() {
  { date -u +%FT%TZ; uptime; echo "containers=$(docker ps -q | wc -l)"
    echo "ci_jobs=$(pgrep -fc Runner.Worker || true)"; } > "$1"
}
read -r -a servers <<< "${SERVERS:-honua geoserver}"
for version in ${VERSIONS:-3.0.2 3.0.1}; do
  if [[ $version == 3.0.1 ]]; then geoserver=$GEOSERVER_301_IMAGE; else geoserver=$GEOSERVER_302_IMAGE; fi
  host_state "$destination/host-before-$version.txt"
  python3 scripts/run-feature-campaign.py --mode "${MODE:-diagnostic}" --protocol ogc \
    --servers "${servers[@]}" --corpus v1 --seed 42 --honua-profile "$profile" \
    --number-matched-policy Exact --compression identity --scenarios "${SCENARIOS:-bbox-small,bbox-medium,equality,mixed:vus:10}" \
    --validation-sample-rate 1 --generator-cpus 8 --honua-image "$honua" --geoserver-image "$geoserver" \
    --postgis-image postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f \
    --k6-image grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755 \
    --test-kms-network "$network" --test-kms-env "$private/env" --output "$destination/$version" "$@"
  host_state "$destination/host-after-$version.txt"
done
