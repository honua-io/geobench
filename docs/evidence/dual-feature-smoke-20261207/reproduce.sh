#!/usr/bin/env bash
# Reproduce both fresh, fully oracle-validated OGC API Features diagnostics.
set -euo pipefail
: "${HONUA_CHECKOUT:?Set HONUA_CHECKOUT to a checkout of honua-server}"
cd "$(git rev-parse --show-toplevel)"
destination=${1:-results/dual-feature-reproduction}
if [[ -e "$destination" ]]; then
  echo "Choose a new results directory." >&2
  exit 1
fi
honua=sha256:7c8b0d91a3014f2f4fc1fd100e6d6b16ee39c0fdcf59419ef691e7f76be4de5a
gs301=sha256:8e483fe8f774bedc815e114b5a6546fdf123e3a004ef18e3a4466bbd65ccdae1
gs302=sha256:08c9f71d5daaf597d73329b792236a205cbd4847bf434d19250ea96c0b735bb0
honua_source=3a8f725a7c767f39dca13f882325ae469244764f
for image in "$honua" "$gs301" "$gs302"; do docker image inspect "$image" >/dev/null; done
emulator_id=$(docker image inspect --format '{{.Id}}' localstack/localstack:3.6.0)
[[ $emulator_id == sha256:231148e6d60d040441ee0b418ab181eaedf30d18bca23ce5b44dfb863c40fb7c ]] || {
  echo "LocalStack image identity differs from the recorded fixture." >&2
  exit 1
}

python3 data/small/generate.py
printf '%s  data/small/init.sql\n' 152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276 | sha256sum -c -
mkdir -p "$destination"
private=$(mktemp -d)
network="gb-feature-smoke-${private##*.}"
network=${network,,}
cleanup() {
  if [[ -s "$private/id" ]]; then docker rm -f "$(cat "$private/id")" >/dev/null; fi
  docker network rm "$network" >/dev/null
  rm -f "$private/id" "$private/env" "$private/start.sh"
  rmdir "$private"
}
docker network create "$network" >/dev/null
trap cleanup EXIT
git -C "$HONUA_CHECKOUT" show "$honua_source:scripts/ci/start-test-kms.sh" > "$private/start.sh"
(umask 077; HONUA_TEST_KMS_ID_FILE="$private/id" bash "$private/start.sh" "$network-kms" "$network" > "$private/env")
for version in 3.0.1 3.0.2; do
  if [[ $version == 3.0.1 ]]; then
    gs=$gs301
    servers=(honua geoserver)
  else
    gs=$gs302
    servers=(geoserver honua)
  fi
  python3 scripts/run-feature-campaign.py --smoke --mode diagnostic --protocol ogc \
    --servers "${servers[@]}" --corpus v1 --seed 42 --honua-profile baseline \
    --number-matched-policy Exact --compression identity --scenarios bbox-small,bbox-medium,equality,mixed:vus:10 \
    --validation-sample-rate 1 --generator-cpus 8 --honua-image "$honua" --geoserver-image "$gs" \
    --postgis-image postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f \
    --k6-image grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755 \
    --test-kms-network "$network" --test-kms-env "$private/env" --output "$destination/$version"
done
python3 docs/evidence/dual-feature-smoke-20261207/verify.py "$destination/3.0.1" "$destination/3.0.2" --events "$destination/events.tsv.gz" > "$destination/receipt.json"
