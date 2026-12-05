#!/usr/bin/env bash
# Run from an isolated Honua Server checkout with Docker and the pinned .NET SDK.
set -euo pipefail
sql_file=$(realpath "$1")
fixture=
if (($# >= 2)); then fixture=$(realpath "$2"); fi
db_image=${POSTGRES_IMAGE:-postgis/postgis:18-3.6}
project_dir=tests/dotnet/Honua.Protocols.OgcApi.UnitTests
fixture_copy="$project_dir/Source/Features/PointWriterProbe.cs"
fixture_installed=false
if [[ -n "$fixture" ]]; then test ! -e "$fixture_copy"; fi

date -u +%FT%TZ
uname -sm
lscpu | sed -n -E '/^(Architecture|Model name|CPU\(s\)):/p'
cat /proc/loadavg
container_id=$(docker run -d --rm --cpus=1 --memory=512m \
    -e POSTGRES_HOST_AUTH_METHOD=trust "$db_image")
cleanup() {
    docker stop "$container_id" >/dev/null || true
    if [[ "$fixture_installed" == true ]]; then rm -f "$fixture_copy"; fi
}
trap cleanup EXIT
for ((attempt=0; attempt<90; attempt++)); do
    if docker exec "$container_id" pg_isready -h localhost -U postgres >/dev/null 2>&1; then break; fi
    sleep 1
done
docker image inspect --format 'docker|{{.Id}}|{{join .RepoDigests ","}}' "$db_image"
docker exec -i "$container_id" psql -XqAt -U postgres -v ON_ERROR_STOP=1 < "$sql_file"
[[ -n "$fixture" ]] || exit 0
(set -o noclobber; : > "$fixture_copy")
fixture_installed=true
cp "$fixture" "$fixture_copy"
dotnet --version
dotnet test "$project_dir/Honua.Protocols.OgcApi.UnitTests.csproj" -m:4 -c Release \
    --filter 'FullyQualifiedName~PointWriterProbe' --logger 'console;verbosity=detailed'
cat /proc/loadavg
