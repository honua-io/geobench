#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "usage: $0 BASELINE_DLL_DIR CANDIDATE_DLL_DIR OUTPUT_DIR" >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
baseline=$(realpath -e "$1")
candidate=$(realpath -e "$2")
mkdir -p "$3"
output=$(realpath "$3")
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
mkdir "$scratch/src"
cp "$here"/RawProbe.cs{,proj} "$scratch/src/"
echo '<configuration><packageSources><clear/></packageSources></configuration>' > "$scratch/NuGet.Config"
dotnet build "$scratch/src/RawProbe.csproj" --disable-build-servers -c Release -p:HonuaPublish="$candidate" \
  --configfile "$scratch/NuGet.Config" -o "$scratch/build"
for arm in baseline candidate; do
  publish=$baseline
  if [[ $arm == candidate ]]; then publish=$candidate; fi
  mkdir "$scratch/$arm"
  for assembly in "$publish"/*.dll; do
    if [[ ${assembly##*/} != Honua.Server.Tests.dll ]]; then ln -s "$assembly" "$scratch/$arm/"; fi
  done
  cp "$scratch/build/Honua.Server.Tests."{dll,runtimeconfig.json} "$scratch/$arm/"
done
DOTNET_PROCESSOR_COUNT=1 DOTNET_TieredCompilation=0 DOTNET_gcServer=0 \
  python3 "$here/measure.py" "$scratch" "$output"
