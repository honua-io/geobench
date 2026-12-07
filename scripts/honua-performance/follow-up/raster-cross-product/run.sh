#!/usr/bin/env bash
# Hold the host benchmark reservation around this entire script.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../.." && pwd)
cd "$root"
: "${GEOBENCH_RASTER_PATH:?Set the staged TIFF path}"
: "${HONUA_REVISION:?Set the verified server source revision}"
: "${HONUA_IMAGE_ID:?Set the expected immutable application image ID}"
: "${HONUA_URL:?Set the retained native-coverage Honua HTTP origin}"
: "${HONUA_CONTAINER:?Set the retained app container}"
: "${HONUA_DB:?Set the retained PostGIS container}"
: "${RASTER_RESULTS:?Set a new output directory}"
export COMPOSE_PROJECT_NAME="${RASTER_FINAL_PROJECT:-gb-raster-final-dec06}"
export COMPOSE_FILE="$root/docker-compose.yml:$root/config/docker-compose.raster-allocator.yml:$here/compose.yml"
export COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
export GEOSERVER_PORT="${GEOSERVER_PORT:-38689}"
export GEOSERVER_EXTRA_JAVA_OPTS="-Xms256m -Xmx768m -XX:+UseG1GC -XX:MaxDirectMemorySize=128m"
export GEOSERVER_INSTALL_EXTENSIONS=false
export GEOSERVER_IMAGE="${GEOSERVER_IMAGE:-geobench-geoserver:features-3.0.1-dec05}"
export POSTGIS_IMAGE="${POSTGIS_IMAGE:-postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f}"
export GEOSERVER_MAX_CONNECTIONS=6 GEOSERVER_MIN_CONNECTIONS=3 GEOSERVER_PREPARED_STATEMENTS=true
geo_image_id="${GEOSERVER_IMAGE_ID:-sha256:8e483fe8f774bedc815e114b5a6546fdf123e3a004ef18e3a4466bbd65ccdae1}"
source_sha="${RASTER_SHA256:-24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b}"
[[ -f "$GEOBENCH_RASTER_PATH" && ! -e "$RASTER_RESULTS" ]]
[[ -z "$(docker compose --profile geoserver ps -aq)" ]]
[[ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")" ]]
[[ "$(docker image inspect "$GEOSERVER_IMAGE" --format '{{.Id}}')" = "$geo_image_id" ]]
if [[ ! -f data/small/init.sql ]]; then python3 data/small/generate.py; fi
trap 'docker compose --profile geoserver down -v' EXIT
docker compose --profile geoserver up --wait -d geoserver
export GS_URL="http://127.0.0.1:$GEOSERVER_PORT" GEOBENCH_TESTS="wcs cog-export"
bash adapters/geoserver/setup.sh
python3 scripts/replay-raster-products.py \
  --source "$GEOBENCH_RASTER_PATH" --source-sha256 "$source_sha" --output "$RASTER_RESULTS" \
  --honua "$HONUA_URL" --honua-revision "$HONUA_REVISION" --honua-image-id "$HONUA_IMAGE_ID" \
  --honua-container "$HONUA_CONTAINER" --honua-db "$HONUA_DB" \
  --geoserver "$GS_URL" --geoserver-image-id "$geo_image_id" \
  --geoserver-container "$(docker compose ps -q geoserver)" \
  --geoserver-db "$(docker compose ps -q postgis-geoserver)"
