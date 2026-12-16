#!/usr/bin/env bash
# Only for an isolated GeoBench Compose project, after the point benchmarks.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
: "${COMPOSE_PROJECT_NAME:?Set the disposable GeoBench project name}"
: "${GS_URL:?Set the GeoServer HTTP origin}"
: "${HONUA_URL:?Set the Honua HTTP origin}"
# Check both endpoints before changing either server's published layer.
check_origin() {
  local service=$1 origin=$2 bindings
  bindings=$(docker port "${COMPOSE_PROJECT_NAME}-$service-1" 8080/tcp)
  if [[ ! $origin =~ ^http://(localhost|127\.0\.0\.1):[0-9]+$ ]] ||
     ! grep -Ex "(127\.0\.0\.1|0\.0\.0\.0):${origin##*:}" <<<"$bindings" >/dev/null; then
    echo "Use the loopback HTTP origin for $service in $COMPOSE_PROJECT_NAME." >&2
    exit 1
  fi
}
check_origin honua "$HONUA_URL"
check_origin geoserver "$GS_URL"
rest="$GS_URL/geoserver/rest"
update() {
  curl -fsS -u "${GS_USER:-admin}:${GS_PASS:-geoserver}" -o /dev/null "$@"
}
update -X POST "$rest/workspaces/geobench/styles" -H 'Content-Type: application/json' \
  -d '{"style":{"name":"bench_gray","filename":"bench_gray.sld"}}'
update -X PUT "$rest/workspaces/geobench/styles/bench_gray" -H 'Content-Type: application/vnd.ogc.sld+xml' \
  --data-binary @"$here/grayscale.sld"
update -X PUT "$rest/layers/geobench:bench_raster" -H 'Content-Type: application/json' \
  -d '{"layer":{"defaultStyle":{"name":"bench_gray","workspace":"geobench"}}}'

docker exec -i "${COMPOSE_PROJECT_NAME}-postgis-honua-1" \
  psql -X -v ON_ERROR_STOP=1 -U geobench -d geobench < "$here/publish-raster.sql"

capabilities="$HONUA_URL/ogc/services/default/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetCapabilities"
for _ in {1..30}; do
  if curl -fsS "$capabilities" | grep -F 'default:bench_raster</' >/dev/null; then
    echo 'Honua advertises default:bench_raster'
    exit 0
  fi
  sleep 1
done
echo 'Honua has not advertised the raster layer. Check the active revision before replay.' >&2
exit 1
