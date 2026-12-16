#!/usr/bin/env bash
# Wait for each running GeoBench profile and its dedicated database.
set -euo pipefail

TIMEOUT="${TIMEOUT:-300}"
INTERVAL=5
ELAPSED=0

echo "Waiting for services (timeout: ${TIMEOUT}s)..."

while [ "${ELAPSED}" -lt "${TIMEOUT}" ]; do
  running=$(docker compose --profile '*' ps --status running --format '{{.Service}}')
  active=false
  healthy=true

  for profile in honua geoserver qgis; do
    db="postgis-$profile"
    server="$profile"
    case "$profile" in
      honua)     url="http://localhost:${HONUA_PORT:-8081}/healthz/live" ;;
      geoserver) url="http://localhost:${GEOSERVER_PORT:-8082}/geoserver/web/" ;;
      qgis)      server=qgis-server
                 url="http://localhost:${QGIS_PORT:-8083}/wfs3/collections" ;;
    esac

    # A partially started pair is active, but never ready.
    if ! grep -Fxq -e "$db" -e "$server" <<< "$running"; then
      continue
    fi
    active=true
    if ! grep -Fxq "$db" <<< "$running" ||
       ! docker compose --profile "$profile" exec -T "$db" \
         pg_isready -h 127.0.0.1 -U geobench -d geobench -q; then
      healthy=false
      echo "  [${ELAPSED}s] $db: not ready"
    fi
    if ! grep -Fxq "$server" <<< "$running" ||
       ! curl -sf --max-time 5 "$url" >/dev/null; then
      healthy=false
      echo "  [${ELAPSED}s] $server: not ready"
    fi
  done

  if [ "$active" = true ] && [ "$healthy" = true ]; then
    echo "All services healthy (${ELAPSED}s)."
    exit 0
  fi

  sleep "${INTERVAL}"
  ELAPSED=$((ELAPSED + INTERVAL))
done

echo "ERROR: Timed out waiting for services after ${TIMEOUT}s."
exit 1
