#!/usr/bin/env bash
# Use with a reserved host. Each call needs an unused state directory and project prefix.
set -euo pipefail
if [[ $# != 5 ]]; then
  echo 'Usage: campaign.sh PARENT_CHECKOUT CANDIDATE_CHECKOUT RUNTIME_VOLUME STATE_DIR PROJECT_PREFIX' >&2
  exit 2
fi
parent=$(realpath "$1")
candidate=$(realpath "$2")
runtime=$3
state=$(realpath -m "$4")
prefix=$5
[[ $prefix =~ ^[a-z0-9][a-z0-9-]*$ ]]
here=$(cd "$(dirname "$0")" && pwd)
follow_up=$(dirname "$(dirname "$here")")
root=$(cd "$follow_up/../../.." && pwd)
cd "$root"
for checkout in "$parent" "$candidate"; do
  if [[ ! -s $checkout/artifacts/perf-managed/Honua.Server.dll || ! -s $checkout/artifacts/perf-managed/Honua.Server.deps.json ]]; then
    echo "Complete the Release publish for $checkout before provisioning." >&2
    exit 1
  fi
done
mkdir -m 700 "$state"
[[ -s data/small/init.sql ]] || python3 data/small/generate.py
docker network create "$prefix-kms"
(umask 077; bash "$parent/scripts/ci/start-test-kms.sh" "$prefix-kms" "$prefix-kms" > "$state/kms.env")
for arm in honua candidate; do
  if [[ $arm == honua ]]; then checkout=$parent; else checkout=$candidate; fi
  revision=$(git -C "$checkout" rev-parse HEAD)
  tag="geobench-equality:$prefix-$arm"
  bash "$follow_up/mixed-http/image.sh" "$checkout/artifacts/perf-managed" "$runtime" "$revision" "$tag" > "$state/$arm-image.log"
  image=$(docker image inspect -f '{{.Id}}' "$tag")
  python3 "$follow_up/bbox/experiment.py" --state "$state" setup "$arm" --project-prefix "$prefix" --image "$image"
done
python3 "$follow_up/bbox/credentials.py" --state "$state" --output "$state/fixture-parity" --verify-fixtures
python3 "$here/run.py" --state "$state" --output "$state/equality" --kms-container "$prefix-kms"
python3 "$here/medium-plan.py" "$state" "$state/medium-plan.json"
