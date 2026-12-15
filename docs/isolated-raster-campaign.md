# Isolated raster measurements on AWS

The raster suite asks three different questions.

* WCS compares GetCoverage responses on both servers.
* GeoTIFF export pairs Honua ImageServer exportImage with GeoServer GetCoverage. Both must return georeferenced TIFFs. The historical test name `cog-export` does not imply a cloud-optimized layout.
* WMS compares PNG rendering on a fixed window and a deterministic sequence of moving windows. A moving request has its own reference image.

Each campaign needs an idle server host and a separate load generator on a private network. Run WMS and numeric exports on independent pairs or sequentially. Start from the same pinned server images and the same fixture in each case. The example layout uses a c7i.4xlarge server host and a c7i.2xlarge generator in one availability zone. On the server host the application gets CPUs 4–5 and 12–13 and its database gets 6–7 and 14–15. Both have a 4 GiB limit. Confirm the CPU sibling layout before reusing these assignments. Run the coordinator on CPUs 0–3 and 8–11.

## Prepare each server host

Use a disposable checkout and a fresh evidence directory. The adapter creates and updates database fixtures. The WMS publication script changes the active metadata revision. Keep this work separate from any non-test database.

Install Docker Compose with `!override` and `!reset` support, Bash, OpenSSH, curl, jq, psql, ripgrep, Python 3.12, Rasterio, NumPy and Pillow. Load the pinned server images into Docker. Set `HONUA_IMAGE`, `POSTGIS_IMAGE`, `GEOSERVER_IMAGE` and `PRIVATE_SUT_IP`. For the managed KMS configuration set `GEOBENCH_AWS_KMS_KEYRING_ARN` and `GEOBENCH_AWS_KMS_CONNECTION_ARN` to two distinct keys in the same region. The Honua container uses the instance profile. The generated override contains variable references. Keep private configuration and resolved environment dumps out of public evidence.

Configure an SSH alias named `generator` with a verified host key and noninteractive access from the server. The generator needs Python 3.12 and Docker with the digest-pinned k6 image from `scripts/generator_ssh.py` loaded in advance. Allow private access from it to the application ports. The PostGIS port stays bound to loopback for the Honua import.

Generate the fixture once with Rasterio 1.5.2 and NumPy 2.5.5 on Python 3.12. Keep a copy of the same TIFF on each server host.

```bash
python3 scripts/prepare-raster-fixture.py "$HOME"
export GEOBENCH_RASTER_PATH="$HOME/bench_raster.tif"
echo "24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b  $GEOBENCH_RASTER_PATH" | sha256sum -c -
```

Run the following from the repository root on each host.

```bash
export COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
export HONUA_PORT=8081 GEOSERVER_PORT=8082 RASTER_DB_PORT=25432
export HONUA_URL="http://localhost:$HONUA_PORT" GS_URL="http://localhost:$GEOSERVER_PORT"
export PGURL="postgresql://geobench:geobench_pass@127.0.0.1:$RASTER_DB_PORT/geobench"
export HONUA_STORAGE_PROFILE=source HONUA_COLLECTION_ID=1 GEOBENCH_RASTER_ENABLED=1
export HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
export GEOSERVER_EXTRA_JAVA_OPTS="-Xms2g -Xmx2g -XX:+UseG1GC"
export GEOSERVER_INSTALL_EXTENSIONS=false GEOSERVER_MAX_CONNECTIONS=6 GEOSERVER_MIN_CONNECTIONS=3
export GEOSERVER_PREPARED_STATEMENTS=true
export GEOBENCH_DB_CPUSET=6-7,14-15 GEOBENCH_APP_CPUSET=4-5,12-13 GEOBENCH_GENERATOR_CPUSET=0-3,8-11
python3 data/small/generate.py
python3 scripts/prepare-aws-compose.py --raster --output "$HOME/aws.yml"
export COMPOSE_FILE="$PWD/docker-compose.yml:$PWD/config/docker-compose.raster-allocator.yml:$HOME/aws.yml:$PWD/config/docker-compose.raster-16.yml"
```

The GeoServer allocator overlay sets two malloc arenas and a 131,072-byte trim threshold. Honua admits up to 16 raster requests from the one benchmark tenant. Both application pools start at three database connections and allow six. The WCS and ImageServer overlay below allows a queue of 100 operations with a 30-second acquisition limit. It leaves the application’s active heavy-work slots unchanged. The k6 client timeout is 10 seconds. A request exceeding that limit fails the trial even if the server completes it later.

## WCS and GeoTIFF export

Honua serves WCS 1.0.0 at `/ogc/services/default/wcs` and ImageServer at `/rest/services/default/ImageServer/exportImage`. GeoServer serves both comparisons through WCS 2.0.1 at `/geoserver/wcs`. The overlapping products use the same GeoServer request. Treat each protocol as a separate question and avoid counting those as independent wins. The source TIFF is loaded into PostGIS for Honua and served as a GeoTIFF store on GeoServer.

Preserve both response-shape files from a short diagnostic run before timing. For each request check the returned dimensions, coordinate reference system, transform, nodata mask and decoded sample values against the aligned source window. The small window is a two-pixel square. GeoServer receives `SCALEFACTOR=128` for that aligned window because explicit output dimensions can produce a shifted crop. Both clients still request the same footprint and 256 × 256 output.

The following example separates the 600 → 256 downsample where GeoServer 3.0.2 returned different samples from the source reference on both tracks. Save it as a failed diagnostic. Never infer performance from this run. If another build passes that check, include `large` on both tracks in all subsequent trials. A product that fails preflight cannot contribute a timing at any concurrency.

```bash
export COMPOSE_FILE="$COMPOSE_FILE:$PWD/config/docker-compose.raster-queue.yml"
mkdir -p results
measure_exports() {
  local name=$1 cpus=$2 status=0
  shift 2
  python3 scripts/run-raster-campaign.py --campaign "$name" --profile baseline \
    --generator-host generator --sut-host "$PRIVATE_SUT_IP" --generator-cpus "$cpus" \
    --window-mode aligned --timeout 10 --keep-going "$@" || status=1
  python3 scripts/summarize-raster-pairs.py --manifest "results/$name-manifest.json" \
    --output "results/$name-summary.json" || status=1
  return "$status"
}

measure_exports raster-diagnostic 4 --wcs large --export large \
  --duration 2 --warmup 1 --repetitions 1 --vus 1
```

Run the remaining products only after inspecting this diagnostic.

```bash
products=(--wcs small medium native256 source16 source384 --export small medium hd512 native256)
measure_exports raster-preflight 4 "${products[@]}" \
  --duration 2 --warmup 1 --repetitions 1 --vus 16
```

The timed series uses five paired repeats at each client count. Each suite starts with a 15-second warm-up at up to five clients. Each product then runs at the target concurrency for 30 seconds with a drain period equal to the request timeout.

```bash
for cpus in 4 8; do
  measure_exports "raster-cal-$cpus" "$cpus" "${products[@]}" \
    --duration 30 --warmup 15 --repetitions 5 --vus 16
done
python3 scripts/compare-raster-calibration.py results/raster-cal-{4,8}-summary.json \
  --output results/raster-calibration.json
measure_exports raster-full 8 "${products[@]}" \
  --duration 30 --warmup 15 --repetitions 5 --vus 1 4 16
```

For each server and output size, decode the preflight TIFF and check
the pixels against the synthetic source. The isolated generator checks
each timed TIFF against the SHA-256 of that server’s validated sample.
The two servers may encode identical pixels differently. A digest
change within one server invalidates the affected comparison pending
inspection, even when the HTTP status and dimensions look correct.

## WMS GetMap on raster imagery

Start from the common setup in a separate project without the export queue override. Both servers use the same grayscale ramp. Each measured request uses WMS 1.3.0 and transparent PNG. The edge window is a diagnostic control. The five timed products cover native resolution at two sizes, zoom, reduction and reprojection.

```bash
export COMPOSE_PROJECT_NAME=gb-imagery-aot GEOBENCH_RASTER_RECEIPT_DIR="$HOME/imagery"
export GEOBENCH_TESTS="cog-export wms-getmap wms-reprojection"
mkdir -p "$GEOBENCH_RASTER_RECEIPT_DIR"
docker compose --profile honua --profile geoserver up -d --wait --wait-timeout 240 \
  postgis-honua postgis-geoserver
docker compose --profile honua --profile geoserver up -d --wait --wait-timeout 240 \
  honua geoserver
bash adapters/honua/setup.sh
bash adapters/geoserver/setup.sh
bash scripts/honua-performance/follow-up/wms-raster/publish.sh
measure_imagery() {
  local name=$1 cpus=$2 attempts=$3
  shift 3
  python3 scripts/replay-wms-raster.py --source "$GEOBENCH_RASTER_PATH" \
    --output "$GEOBENCH_RASTER_RECEIPT_DIR/$name" --project "$COMPOSE_PROJECT_NAME" \
    --honua "$HONUA_URL" --geoserver "$GS_URL" --repeats 6 --attempts "$attempts" \
    --warm-per-client 2 --generator-host generator --sut-host "$PRIVATE_SUT_IP" \
    --generator-cpus "$cpus" "$@"
}
measure_imagery preflight 4 512 --clients 1 4 16 --preflight-only
```

Recheck every fixed image against the hash of a verified PNG for the same arm. Moving windows share a deterministic sequence across arms. Validate each response against its own expected pixels. Run six repetitions so each server goes first three times in each cell.

```bash
calibrate_imagery() {
  local prefix=$1 mode=$2 attempts=$3
  shift 3
  for cpus in 4 8; do
    measure_imagery "${prefix}$mode-cal-$cpus" "$cpus" "$attempts" --clients 16 "$@"
  done
  python3 scripts/compare-raster-calibration.py \
    "$GEOBENCH_RASTER_RECEIPT_DIR/${prefix}$mode-cal-4/summary.json" \
    "$GEOBENCH_RASTER_RECEIPT_DIR/${prefix}$mode-cal-8/summary.json" \
    --output "$GEOBENCH_RASTER_RECEIPT_DIR/${prefix}$mode-calibration.json"
}
calibrate_imagery "" fixed 512
measure_imagery fixed 8 512 --clients 1 4 16
calibrate_imagery "" moving 512 --moving
measure_imagery moving 8 512 --clients 1 4 16 --moving
```

A follow-up calibration can use longer blocks across the entire matrix if the short trials show substantial p95 variation. Retain all original results. Use one complete calibration series for a report and disclose any failures from either series.

```bash
export GEOBENCH_RASTER_RECEIPT_DIR="$HOME/extended-imagery"
calibrate_imagery "" fixed 4096 --retain-failed-bodies
calibrate_imagery "" moving 4096 --moving --retain-failed-bodies
```

The extended trials save failed response bodies under `failed-bodies/<SHA256>.body` after each timed block. Match them to the hashes in `attempts.csv.gz`. Treat them as private until reviewed for sensitive service details.

## Review and cleanup

Both calibration commands compare throughput and p95 at 16 clients between the four-CPU and eight-CPU generator allocations. Each server must stay within 5% on both metrics for a product to qualify. An invalid pair or an unverified calibration prevents a timing claim. Keep every command’s exit status, the raw run directories, manifests, summaries, calibration reports and original source digest. The WMS directories include per-attempt CSV files, block order, generator identity, image samples and oracle reports. The export directories include the full k6 logs, generator receipts, response samples and server metadata.

Archive and verify these records before removing the disposable Compose volumes. On the imagery host, in the same isolated project, run `docker compose --profile honua --profile geoserver down -v`. Release the temporary instances and campaign-specific resources through the AWS campaign owner.
