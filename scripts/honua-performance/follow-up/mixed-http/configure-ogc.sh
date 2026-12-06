#!/usr/bin/env bash
set -euo pipefail
: "${HONUA_URL:?bootstrap URL required}"
api() {
  curl --fail-with-body -sS -H "X-API-Key: ${HONUA_API_KEY:-GeoBench-Admin-Key-2026!}" \
    -H 'Content-Type: application/json' "$@"
}
endpoint=$HONUA_URL/api/v1/admin
connection=$(api "$endpoint/connections" | jq -er '.data[] | select(.name=="geobench-postgis").connectionId')
layers=$endpoint/connections/$connection/layers
publish() {
  local table=$1 type=$2 key=$3 mode=$4 expected=$5 job job_url payload
  payload=$(jq -n --arg table "$table" --arg type "$type" --arg key "$key" --arg mode "$mode" \
    '{schema:"public",table:$table,layerName:$table,geometryColumn:"geom",geometryType:$type,srid:4326,
      primaryKey:$key,storageMode:$mode,fields:[$key,"feature_name"],serviceName:"default",enabled:true}')
  job=$(api -X POST "$layers" -d "$payload")
  if jq -e '.data.jobId' <<< "$job" >/dev/null; then
    job_url=$layers/jobs/$(jq -r '.data.jobId | @uri' <<< "$job")
    for _ in $(seq 1 120); do
      job=$(api "$job_url")
      case $(jq -r '.data.status' <<< "$job") in
        Completed) break ;;
        Queued|Processing) sleep 1 ;;
        *) jq . <<< "$job" >&2; return 1 ;;
      esac
    done
  fi
  jq -e --argjson id "$expected" '(.data.storageLayerId // .data.layerId) == $id' <<< "$job"
}
publish bench_native_points Point objectid source 3
publish bench_encoded_polygons Polygon id managed 4
