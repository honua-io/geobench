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
job=$(api -X POST "$layers" -d '{
  "schema":"public","table":"bench_polygons","layerName":"bench_polygons","description":"GeoBench mixed HTTP polygons",
  "geometryColumn":"geom","geometryType":"Polygon","srid":4326,"primaryKey":"id","storageMode":"source",
  "fields":["id","feature_name","event_time"],"serviceName":"default","enabled":true
}')
if jq -e '.data.jobId' <<< "$job" >/dev/null; then
  job_url=$layers/jobs/$(jq -r '.data.jobId | @uri' <<< "$job")
  for _ in $(seq 1 120); do
    job=$(api "$job_url")
    case $(jq -r '.data.status' <<< "$job") in
      Completed) break ;;
      Queued|Processing) sleep 1 ;;
      *) jq . <<< "$job" >&2; exit 1 ;;
    esac
  done
fi
jq -e '(.data.storageLayerId // .data.layerId) == 2' <<< "$job"
service_index=$(api "$layers?serviceName=default" | jq -er '.data.items[] | select(.layerName=="bench_polygons").serviceLayerIndex')
api -X PUT "$endpoint/services/default/layers/$service_index/metadata" \
  -d '{"timeInfo":{"startTimeField":"event_time"}}' | jq -e '.data.timeInfo.startTimeField == "event_time"'
