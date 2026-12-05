#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 4 ]]; then
  echo "usage: $0 BASELINE_PUBLISH CANDIDATE_PUBLISH OUTPUT_DIR PAGE_FINGERPRINTS_JSON" >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
baseline=$(realpath "$1")
candidate=$(realpath "$2")
fingerprints=$(realpath -e "$4")
mkdir -p "$3"
output=$(realpath "$3")
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
dotnet_bin=$(command -v "${DOTNET_BIN:-dotnet}")
mkdir -p "$scratch/src"
cp "$here"/WriterProbe.cs{,proj} "$scratch/src/"
echo '<configuration><packageSources><clear/></packageSources></configuration>' > "$scratch/NuGet.Config"
(cd "$scratch/src" && "$dotnet_bin" build -c Release -p:HonuaPublish="$candidate" \
  --configfile "$scratch/NuGet.Config" -o "$scratch/build")
for arm in baseline candidate; do
  publish=$baseline
  if [[ $arm == candidate ]]; then
    publish=$candidate
  fi
  mkdir "$scratch/$arm"
  ln -s "$publish"/*.dll "$publish"/Honua.Server.{runtimeconfig,deps}.json "$scratch/$arm/"
  cp "$scratch/build/Honua.Server.Tests.dll" "$scratch/$arm/"
done
PYTHONDONTWRITEBYTECODE=1 PYTHONOPTIMIZE=0 DOTNET_PROCESSOR_COUNT=1 DOTNET_TieredCompilation=0 python3 "$here/measure.py" \
  "$scratch" "$dotnet_bin" "$output" "$fingerprints"
