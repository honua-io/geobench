# Single-raster WCS export experiment

Run from the GeoBench repository root. The baseline and candidate use the same read-only, imported raster in one dedicated database. Both application processes stay up and take turns serving load. PostgreSQL is configured with production defaults for JIT and plan selection. HTTP diagnostic capture enables SQL duration logging only on the dedicated database and restores its previous setting before timing.

## Fixture

Use managed PostGIS/all-protocol Honua images built with the commands in [the mixed HTTP setup](../mixed-http/SETUP.md). Select fresh project names and unused localhost ports. The adapter needs Docker Compose v2, curl, jq, psql, Python and ripgrep. Run the Python commands in an environment containing rasterio and NumPy.

```bash
export COMPOSE_PROJECT_NAME=gb-wcs-replay
export RASTER_BASE_IMAGE=geobench/honua-mixed:99531f8e44a
export HONUA_PORT=38681 RASTER_DB_PORT=38682 RASTER_CANDIDATE_PORT=38683
export RASTER_STATE="$PWD/results/wcs-replay"
mkdir -p "$RASTER_STATE"
python3 scripts/prepare-raster-fixture.py "$RASTER_STATE"
export GEOBENCH_RASTER_PATH="$RASTER_STATE/bench_raster.tif"
```

Supply a local KMS emulator to support native publication. Use an existing isolated test network and private environment file, or create them as follows.

```bash
export RASTER_KMS_NETWORK="${COMPOSE_PROJECT_NAME}-kms"
export RASTER_KMS_ENV="$RASTER_STATE/kms.env"
docker network create "$RASTER_KMS_NETWORK"
docker run -d --name "$RASTER_KMS_NETWORK" --network "$RASTER_KMS_NETWORK" \
  --cpus 1 --memory 1g -e SERVICES=kms -e AWS_DEFAULT_REGION=us-east-1 \
  localstack/localstack@sha256:231148e6d60d040441ee0b418ab181eaedf30d18bca23ce5b44dfb863c40fb7c
until docker exec "$RASTER_KMS_NETWORK" awslocal kms list-keys >/dev/null 2>&1; do sleep 1; done
key() { docker exec "$RASTER_KMS_NETWORK" awslocal kms create-key --key-spec SYMMETRIC_DEFAULT --key-usage ENCRYPT_DECRYPT --query KeyMetadata.Arn --output text; }
(umask 077
cat > "$RASTER_KMS_ENV" <<ENV
AWS_REGION=us-east-1
AWS_ACCESS_KEY_ID=test
AWS_SECRET_ACCESS_KEY=test
AWS_ENDPOINT_URL_KMS=http://$RASTER_KMS_NETWORK:4566
Operations__SecretChannel__KeyRingProvider=AwsKms
Operations__SecretChannel__AwsKmsKeyArn=$(key)
Operations__SecretChannel__AwsKmsConnectionKeyArn=$(key)
ENV
)
```

```bash
suite=scripts/honua-performance/follow-up/raster-window
bash "$suite/stack.sh" up
db="$COMPOSE_PROJECT_NAME-postgis-honua-1"
python3 "$suite/experiment.py" capture --base "http://localhost:$HONUA_PORT" --db "$db" --output "$RASTER_STATE/base"
python3 "$suite/verify.py" --source "$GEOBENCH_RASTER_PATH" --output "$RASTER_STATE/base"
python3 "$suite/experiment.py" plans --db "$db" --output "$RASTER_STATE/base" --repetitions 3
```

The fixture receipt verifies 435 native blocks, the source digest and zero pre-generated presentation tiles. WCS reads native raster blocks. The single-layer public WCS coverage name is discovered from GetCapabilities. The adapter posts an explicit empty list of presentation zoom levels during import. A request to pre-generate a zoom-zero presentation tile exceeded a 30-second import-command timeout on this fixture.

## Paired HTTP runs

```bash
export RASTER_CANDIDATE_IMAGE=geobench/honua-wcs-window:FULL_CANDIDATE_COMMIT
bash "$suite/stack.sh" candidate
python3 "$suite/experiment.py" capture --base "http://localhost:$RASTER_CANDIDATE_PORT" --db "$db" --output "$RASTER_STATE/candidate"
python3 "$suite/verify.py" --source "$GEOBENCH_RASTER_PATH" --output "$RASTER_STATE/candidate"
python3 "$suite/replay_http.py" --baseline "http://localhost:$HONUA_PORT" \
  --candidate "http://localhost:$RASTER_CANDIDATE_PORT" --capture "$RASTER_STATE/base" \
  --db "$db" --output "$RASTER_STATE/paired" --clients 2 --pairs 3 --cycles 8
python3 "$suite/controls.py" --baseline "http://localhost:$HONUA_PORT" \
  --candidate "http://localhost:$RASTER_CANDIDATE_PORT" --db "$db" --state "$RASTER_STATE" \
  --baseline-capture base --source "$GEOBENCH_RASTER_PATH"
python3 "$suite/resources.py" --baseline "$COMPOSE_PROJECT_NAME-honua-1" \
  --candidate "$COMPOSE_PROJECT_NAME-candidate" --db "$db" --output "$RASTER_STATE/resources.json"
python3 "$suite/metadata_controls.py" --db "$db" --output "$RASTER_STATE/metadata-controls.json"
python3 "$suite/jit_control.py" --db "$db" --candidate-capture "$RASTER_STATE/candidate" --output "$RASTER_STATE/jit-control.json"
python3 "$suite/evidence.py" archive --state "$RASTER_STATE" --output "$RASTER_STATE/archive"
bash "$suite/stack.sh" down
```

If the example created the KMS container and network, remove those two named resources after the study. Keep the state folder for auditing and analysis.

Each SQL plan sample uses a fresh PostgreSQL backend and a prepared statement with the exact Npgsql parameter types and values. One warmup and three measured rounds rotate the four SQL variants. EXPLAIN ANALYZE uses BUFFERS with node timing disabled. Returned bytes and all eight metadata fields are checked before timing each shape. The independent source oracle uses rasterio/GDAL nearest-neighbor resampling, validates CRS, dimensions, transform, bands, data type and nodata, and compares every output cell and validity mask. Each timed HTTP request uses an identity-encoded persistent connection, verifies MIME, status and the entire payload SHA-256. The load process records per-request durations, errors, whole-block throughput, median and nearest-rank p95.

The separate metadata experiment compares four queries. It replays the server's primary-raster metadata lookup, a one-block NoData lookup, a source-only ordered lookup using ST_BandMetadata, and a source-only single-band shortcut. It verifies the complete returned row and records PostgreSQL relation accesses and psql execution time. Each query runs once for warmup and four times for measurement, rotating through all four positions. A second pass prepares all four statements on one PostgreSQL connection and repeats the rotation with its PostGIS library and catalog caches warmed, as on a pooled connection. A separate grid-only lower bound omits the two NoData result fields and verifies every remaining field against the source row. The timed HTTP windows separately identify the primary metadata and export statements using pg_stat_statements.

The JIT control compares PostgreSQL defaults with a session-local `jit=off` on the captured candidate query, using the native small and projected windows. It verifies the bytes and all eight metadata fields before four alternating pairs. The first pair warms the query paths. Every connection closes before the next sample.
