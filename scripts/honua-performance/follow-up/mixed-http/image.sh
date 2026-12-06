#!/usr/bin/env bash
# Package an exact framework-dependent Linux Honua publish for GeoBench Compose.
set -euo pipefail
if [[ $# != 4 ]]; then
  echo "Usage: image.sh PUBLISH_DIR RUNTIME_VOLUME FULL_SERVER_GIT_SHA LOCAL_IMAGE_TAG" >&2
  exit 2
fi
publish=$(realpath "$1")
runtime=$2 revision=$3 image=$4
[[ -s $publish/Honua.Server.dll && $revision =~ ^[a-f0-9]{40}$ ]]
version=$(jq -er '.libraries | keys[] | select(startswith("Honua.Server/")) | split("/")[1]' "$publish/Honua.Server.deps.json")
published=$(date -u -r "$publish/Honua.Server.dll" +%Y-%m-%dT%H:%M:%SZ)
docker volume inspect "$runtime" >/dev/null
base=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
helper=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
ctx=$(mktemp -d)
trap 'rm -rf -- "$ctx"' EXIT
mkdir "$ctx/runtime"
docker run --rm --network none --read-only --mount "type=volume,src=$runtime,dst=/runtime,readonly" \
  --entrypoint tar "$helper" -C /runtime -cf - . | tar -xf - -C "$ctx/runtime"
[[ -x $ctx/runtime/dotnet ]]
cp -a "$publish" "$ctx/publish"
cat > "$ctx/Dockerfile" <<'DOCKER'
ARG BASE
FROM ${BASE}
ARG REVISION
LABEL org.opencontainers.image.revision=${REVISION}
ENV DOTNET_ROOT=/usr/share/dotnet ASPNETCORE_CONTENTROOT=/candidate HONUA_GIT_SHA=${REVISION}
WORKDIR /candidate
COPY runtime/ /usr/share/dotnet/
COPY publish/ /candidate/
ENTRYPOINT ["/usr/share/dotnet/dotnet", "/candidate/Honua.Server.dll"]
ARG VERSION
ARG PUBLISHED
LABEL honua.runtime.compilation="jit" \
      honua.runtime.entrypoint="/usr/share/dotnet/dotnet /candidate/Honua.Server.dll" \
      honua.runtime.distribution="geobench" \
      org.opencontainers.image.created="${PUBLISHED}" \
      org.opencontainers.image.version="${VERSION}+${REVISION}"
DOCKER
docker build --build-arg "BASE=$base" --build-arg "REVISION=$revision" \
  --build-arg "VERSION=$version" --build-arg "PUBLISHED=$published" -t "$image" "$ctx"
docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$image"
