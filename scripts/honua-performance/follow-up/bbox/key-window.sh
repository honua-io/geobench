#!/usr/bin/env bash
# Run under the shared build/timing semaphore on the diagnostic Docker host.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")/../../../.." && pwd)
cd "$root"
if [[ $# != 2 ]]; then echo "usage: key-window.sh HONUA_IMAGE FRESH_RESULTS_DIRECTORY" >&2; exit 2; fi
image=$(docker image inspect --format '{{.Id}}' "$1")
state=$(realpath -m "$2")
[[ $state == "$root"/results/* && ! -e $state ]] || { echo "Choose a fresh directory beneath results/" >&2; exit 2; }
revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
[[ $revision == 97e21e5454f013c4e95bed86359107587ec6f34a ]] || { echo "Unexpected server revision: $revision" >&2; exit 2; }
kms_digest=localstack/localstack@sha256:231148e6d60d040441ee0b418ab181eaedf30d18bca23ce5b44dfb863c40fb7c
[[ $(docker image inspect --format '{{.Id}}' "$kms_digest") == "$(docker image inspect --format '{{.Id}}' localstack/localstack:3.6.0)" ]]
mkdir "$state"
git -C "${HONUA_CHECKOUT:-$root/../honua-server}" show 3a8f725a7c767f39dca13f882325ae469244764f:scripts/ci/start-test-kms.sh > "$state/start-test-kms.sh"
prefix="gb-key-window-$$"
network="$prefix-kms"
docker network create "$network" >/dev/null
cleanup() {
  local arm
  for arm in honua candidate; do
    if [[ -s "$state/$arm/compose.json" ]]; then
      docker compose -p "$prefix-$arm" -f "$state/$arm/compose.json" down -v >/dev/null || return 1
    fi
  done
  if [[ -s "$state/kms.id" ]]; then docker rm -f "$(cat "$state/kms.id")" >/dev/null; fi
  docker network rm "$network" >/dev/null
  rm -f "$state/kms.env" "$state"/{honua,candidate}/{compose,handoff}.json
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP
HONUA_TEST_KMS_ID_FILE="$state/kms.id" bash "$state/start-test-kms.sh" "$network" "$network" > "$state/kms.env"
if [[ ! -f data/small/init.sql ]]; then python3 data/small/generate.py; fi
for arm in honua candidate; do
  python3 scripts/honua-performance/follow-up/bbox/experiment.py --state "$state" setup "$arm" \
    --project-prefix "$prefix" --image "$image" --key-window-trial
done
python3 scripts/honua-performance/follow-up/bbox/key_window.py run "$state"
