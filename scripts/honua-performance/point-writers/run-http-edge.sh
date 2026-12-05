#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 5 && $# != 6 ]]; then
  echo "Usage: $0 BASE_PUBLISH CANDIDATE_PUBLISH RUNTIME_VOLUME LOOPBACK_PORT NEW_OUTPUT_DIRECTORY [START_TEST_KMS_SCRIPT]" >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd -P)
root=$(cd "$here/../../.." && pwd -P)
base=$(realpath -e "$1")
candidate=$(realpath -e "$2")
kms_helper=
if [[ $# == 6 ]]; then kms_helper=$(realpath -e "$6"); fi
mkdir -- "$5"
out=$(realpath "$5")
cd "$root"
export COMPOSE_DISABLE_ENV_FILE=1
unset COMPOSE_ENV_FILES COMPOSE_PROFILES Database__ForceCustomPlanForPointViewports
unset HONUA_ADMIN_PASSWORD HONUA_API_KEY HONUA_KEYRING_SECRET PYTHONOPTIMIZE
export COMPOSE_FILE="$root/docker-compose.yml:$here/../http-read/compose-http.yml"
COMPOSE_PROJECT_NAME="geobench-edge-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
export COMPOSE_PROJECT_NAME
export PERF_PUBLISH=$base PERF_RUNTIME_VOLUME=$3 HONUA_PORT=$4
export PERF_SEED="$here/http-edge-seed.sql" PERF_COUNT_POLICY=OmitWhenExpensive
export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
export HONUA_URL="http://localhost:$HONUA_PORT"
compose=(docker compose --profile honua)
scratch=$(mktemp -d)
cleanup() {
  if [[ $? != 0 ]]; then "${compose[@]}" logs --tail=200 honua > "$out/startup.log" 2>&1 || true; fi
  if [[ -s "$scratch/kms.id" ]]; then docker rm -f "$(cat "$scratch/kms.id")" >/dev/null; fi
  "${compose[@]}" down --volumes
  rm -r -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
unset PERF_ENTRYPOINT PERF_CONTENT_ROOT
export PERF_HTTP_ENVIRONMENT=Production
if [[ -n $kms_helper ]]; then
  "${compose[@]}" up -d --wait --wait-timeout 240 postgis-honua
  export PERF_KMS_ENV_FILE="$scratch/kms.env"
  HONUA_TEST_KMS_ID_FILE="$scratch/kms.id" bash "$kms_helper" "$COMPOSE_PROJECT_NAME-kms" "${COMPOSE_PROJECT_NAME}_default" > "$PERF_KMS_ENV_FILE"
  export COMPOSE_FILE="$COMPOSE_FILE:$here/compose-http-kms.yml"
  export PERF_KEY_PROVIDER=AwsKms
else
  export PERF_ENTRYPOINT=/app/Honua.Server PERF_CONTENT_ROOT=/app
  export PERF_KEY_PROVIDER=legacy
fi
"${compose[@]}" up -d --wait --wait-timeout 240 honua
python3 "$here/http-edge.py" setup "$out"
unset PERF_ENTRYPOINT PERF_CONTENT_ROOT
for arm in baseline candidate; do
  [[ $arm != candidate ]] || PERF_PUBLISH=$candidate
  "${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 150 honua
  python3 "$here/http-edge.py" capture "$out" "$arm"
done
python3 "$here/http-edge.py" compare "$out"
