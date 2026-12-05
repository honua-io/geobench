#!/usr/bin/env bash
# Read cumulative CPU counters for a running container via the local Docker daemon.
set -euo pipefail
container_id=$(docker inspect --type container --format '{{.Id}}' "${1:?provide a container ID or name}")
if [[ -n ${DOCKER_CONTEXT:-} || -z ${DOCKER_HOST:-} ]]; then
  endpoint=$(docker context inspect --format '{{(index .Endpoints "docker").Host}}')
else
  endpoint=$DOCKER_HOST
fi
[[ $endpoint == unix://* ]] || { echo "Local Docker Unix socket required for CPU snapshots" >&2; exit 1; }
curl --fail --silent --show-error --max-time 10 --unix-socket "${endpoint#unix://}" \
  "http://localhost/containers/$container_id/stats?stream=false&one-shot=true" |
  jq -er '.cpu_stats | [.cpu_usage.total_usage, .throttling_data.throttled_time]
    | if all(.[]; type == "number" and . >= 0) then
        "usage_usec \(.[0] / 1000 | floor)\nthrottled_usec \(.[1] / 1000 | floor)"
      else error("Docker did not report cumulative CPU and throttling counters") end'
