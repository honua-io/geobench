#!/usr/bin/env bash
set -euo pipefail
publish_dir=${1:?usage: overlay.sh PUBLISH_DIR [IMAGE_TAG]}
tag=${2:-geobench/honua-ogc-stages:99531f8e44a}
base=geobench/honua-mixed:99531f8e44a
expected=sha256:9924b5755ff5c8ead80c6fe78c02a22a8da09712921929ea13b4d31b41a07f42
[[ "$(docker image inspect --format '{{.Id}}' "$base")" == "$expected" ]]
context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
cp "$publish_dir"/Honua.{Postgres,Postgres.Shared,Protocols.OgcApi}.dll "$context"
cat > "$context/Dockerfile" <<'DOCKER'
FROM geobench/honua-mixed:99531f8e44a
LABEL io.geobench.diagnostic="ogc-bbox-stage-stopwatches"
COPY Honua.Postgres.dll Honua.Postgres.Shared.dll Honua.Protocols.OgcApi.dll /candidate/
DOCKER
docker build --network=none -t "$tag" "$context"
docker image inspect --format '{{.Id}}' "$tag"
