#!/usr/bin/env bash
set -euo pipefail

# A command-line value would override ALTER SYSTEM, which the table total
# probe uses to log statements for a short time before the load.
psql --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" --set=ON_ERROR_STOP=1 \
  --set=threshold="${POSTGIS_LOG_MIN_DURATION_STATEMENT:--1}" <<'SQL'
ALTER SYSTEM SET log_min_duration_statement = :'threshold';
SQL
