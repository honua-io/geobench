#!/usr/bin/env bash
# Create or remove a private paired server stack for the mixed HTTP replay.
set -euo pipefail
umask 077
usage() {
  echo "Usage: stack.sh up NEW_STATE_DIR BASE_PORT CANDIDATE_PORT BASE_IMAGE CANDIDATE_IMAGE" >&2
  echo "       stack.sh down STATE_DIR" >&2
  exit 2
}
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
repo=$(cd -- "$here/../../../.." && pwd -P)
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
export COMPOSE_FILE="$repo/docker-compose.yml:$here/compose.yml" COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
unset COMPOSE_ENV_FILES COMPOSE_PROFILES HONUA_CONTAINER_USER HONUA_ADMIN_PASSWORD HONUA_API_KEY HONUA_KEYRING_SECRET
unset HONUA_CONNECTION_NAME HONUA_SERVICE_NAME HONUA_COLLECTION_ID PGURL GEOBENCH_CORPUS GEOBENCH_TESTS
unset HONUA_POINT_STYLE_COLOR HONUA_POINT_STYLE_RADIUS HONUA_RESTART_ON_VERIFY_FAIL POSTGIS_LOG_MIN_DURATION_STATEMENT
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
export HONUA_STORAGE_PROFILE=source HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
dc() { docker compose --profile honua "$@"; }
pg() { dc exec -T postgis-honua psql -X -v ON_ERROR_STOP=1 -U geobench -d geobench "$@"; }
case ${1:-} in
  up)
    [[ $# == 6 && $3 != "$4" ]] || usage
    for port in "$3" "$4"; do
      if [[ ! $port =~ ^[1-9][0-9]{0,4}$ ]] || ((port > 65535)); then usage; fi
    done
    base_image=$(docker image inspect --format '{{.Id}}' "$5")
    candidate_image=$(docker image inspect --format '{{.Id}}' "$6")
    mkdir -- "$2"
    state=$(cd -- "$2" && pwd -P)
    COMPOSE_PROJECT_NAME="gb-mixed-http-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
    jq -n --arg project "$COMPOSE_PROJECT_NAME" --arg port "$3" --arg candidatePort "$4" \
       --arg base "$base_image" --arg candidate "$candidate_image" \
       '{project:$project,port:$port,candidatePort:$candidatePort,base:$base,candidate:$candidate}' > "$state/stack.json"
    ;;
  down)
    [[ $# == 2 ]] || usage
    state=$(cd -- "$2" && pwd -P)
    COMPOSE_PROJECT_NAME=$(jq -er '.project | select(test("^gb-mixed-http-[0-9a-f]{32}$"))' "$state/stack.json")
    ;;
  *) usage ;;
esac
export COMPOSE_PROJECT_NAME MIXED_SEED="$state/init.sql" HONUA_PORT
HONUA_PORT=$(jq -er '.port' "$state/stack.json")
export MIXED_KMS_ENV="$state/kms.env"
export HONUA_IMAGE
HONUA_IMAGE=$(jq -er '.base' "$state/stack.json")
export HONUA_URL="http://localhost:$HONUA_PORT"
if [[ $1 == down ]]; then
  # The detached candidate is a Compose one-off container with this unique project label.
  candidate=$(docker ps -aq --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" --filter "name=^/$COMPOSE_PROJECT_NAME-candidate$")
  if [[ -n $candidate ]]; then docker rm -f "$candidate" >/dev/null; fi
  dc down --volumes --remove-orphans
  exit
fi
python3 "$repo/data/small/generate.py" --count 100000 --output "$MIXED_SEED"
chmod 0644 "$MIXED_SEED"
point_seed_hash=$(sha256sum "$MIXED_SEED" | cut -d' ' -f1)
[[ $point_seed_hash == 152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276 ]]
dc up -d --wait --wait-timeout 240 postgis-honua mixed-kms
kms() { dc exec -T mixed-kms awslocal kms "$@"; }
for _ in $(seq 1 60); do
  if kms list-keys >/dev/null 2>&1; then break; fi
  sleep 1
done
make_key() { kms create-key --key-spec SYMMETRIC_DEFAULT --key-usage ENCRYPT_DECRYPT --query KeyMetadata.Arn --output text; }
ring=$(make_key)
connections=$(make_key)
[[ $ring == arn:aws:kms:* && $connections == arn:aws:kms:* && $ring != "$connections" ]]
cat > "$MIXED_KMS_ENV" <<EOF
AWS_REGION=us-east-1
AWS_ACCESS_KEY_ID=test
AWS_SECRET_ACCESS_KEY=test
AWS_ENDPOINT_URL_KMS=http://mixed-kms:4566
Operations__SecretChannel__KeyRingProvider=AwsKms
Operations__SecretChannel__AwsKmsKeyArn=$ring
Operations__SecretChannel__AwsKmsConnectionKeyArn=$connections
EOF
storage=${COMPOSE_PROJECT_NAME}_mixed-storage
docker volume create --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --label com.docker.compose.volume=mixed-storage "$storage" >/dev/null
docker run --rm --network none -v "$storage:/storage" --entrypoint chown "$POSTGIS_IMAGE" 1001:1001 /storage
pg -c 'CREATE EXTENSION IF NOT EXISTS postgis_raster'
dc up -d --wait --wait-timeout 240 honua
# shellcheck disable=SC2317  # Called in the adapter's child shell.
psql() { shift; docker compose --profile honua exec -T postgis-honua psql -X -U geobench -d geobench "$@"; }
export -f psql
bash "$repo/adapters/honua/setup.sh" > "$state/setup-points.log" 2>&1
unset -f psql
pg < "$here/fixture.sql"
bash "$here/configure-polygons.sh"
pg < "$here/raster.sql"
pg < "$here/ogc-data.sql"
bash "$here/configure-ogc.sh"
pg < "$here/ogc-encoded-graph.sql"
dc restart honua
dc up -d --wait --wait-timeout 240 honua
pg -Atf - < "$here/fixture-evidence.sql" > "$state/data.json"
jq -e '.point_count == 100000 and .polygon_count == 400 and .min_polygon_vertices == 513 and
       .max_polygon_vertices == 513 and .unique_temporal_dates == 400 and .raster_block == [256,256,2] and
       .native_point_count == 8 and .encoded_count == 8 and .encoded_last_id == .encoded_first_id + 7 and
       .encoded_min_vertices == 513 and .encoded_max_vertices == 513 and
       .encoded_primary_binding == "binding-layer-4" and .encoded_uses_inherited_binding and
       .vector_bindings.bench_encoded_polygons.table == "features" and
       (.vector_bindings | keys == ["bench_encoded_polygons","bench_native_points","bench_points","bench_polygons"] and
         all(to_entries[] | select(.key != "bench_encoded_polygons");
             .value.schema == "public" and .value.table == .key and .value.source_backed == true))' \
   "$state/data.json" >/dev/null
encoded_first_id=$(jq -er '.encoded_first_id' "$state/data.json")
# Honua generates a public WFS typename per service connection. Discover it from capabilities.
wfs_type=$(curl -fsS "$HONUA_URL/wfs?service=WFS&request=GetCapabilities" | python3 -c '
import sys, xml.etree.ElementTree as ET
names = [n.text for n in ET.parse(sys.stdin).findall(".//{*}FeatureType/{*}Name") if n.text.endswith("-2")]
if len(names) != 1: raise SystemExit("Expected one advertised polygon typename")
print(names[0])')
layers=$(curl -fsS "$HONUA_URL/rest/services/default/FeatureServer?f=json")
point_index=$(jq -er '.layers[] | select(.name=="bench_points").id' <<< "$layers")
polygon_index=$(jq -er '.layers[] | select(.name=="bench_polygons").id' <<< "$layers")
jq --argjson encoded "$encoded_first_id" --arg wfs "$wfs_type" --argjson point "$point_index" --argjson poly "$polygon_index" \
  '.native_collection="3" | .encoded_polygon_collection="4" | .encoded_first_id=$encoded | .wfs_type=$wfs | .point_layer=$point | .polygon_layer=$poly | .wms_layer=($poly|tostring)' \
  "$here/fixture.json" > "$state/fixture.json"
candidate=$COMPOSE_PROJECT_NAME-candidate
HONUA_IMAGE=$candidate_image dc run -d --no-deps --name "$candidate" -p "127.0.0.1:$4:8080" honua > "$state/candidate-container"
for _ in $(seq 1 90); do
  status=$(docker inspect --format '{{.State.Health.Status}}' "$candidate")
  [[ $status == healthy ]] && break
  [[ $status == starting ]] || { docker logs --tail 30 "$candidate" >&2; exit 1; }
  sleep 2
done
[[ $status == healthy ]]
docker inspect "$(dc ps -q honua)" "$candidate" "$(dc ps -q postgis-honua)" "$(dc ps -q mixed-kms)" | jq \
  '[.[] | {name:.Name,image:.Image,revision:.Config.Labels["org.opencontainers.image.revision"],
    runtime_compilation:.Config.Labels["honua.runtime.compilation"],entrypoint:.Config.Entrypoint,cpu_nano:.HostConfig.NanoCpus,
    memory_bytes:.HostConfig.Memory,health:.State.Health.Status,settings:[.Config.Env[]|select(test("^(PUBLIC_BASE_URL|Cache__|Limits__Connections__)"))]}]' \
  > "$state/containers.json"
sha256sum "$MIXED_SEED" "$here/"{fixture,raster,ogc-data,ogc-encoded-graph}.sql > "$state/fixture.sha256"
echo "Baseline $HONUA_URL, candidate http://localhost:$4, fixture $state/fixture.json"
