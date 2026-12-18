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

For the local raster import, configure the host’s psql client with a password file (`~/.pgpass`, mode `0600`). Use host `127.0.0.1`, port `25432`, database and user `geobench`, and the `postgis-honua` service password from Compose. Keep that file outside the repository and the evidence archive.

Run the following from the repository root on each host.

```bash
export COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
export HONUA_PORT=8081 GEOSERVER_PORT=8082 RASTER_DB_PORT=25432
export HONUA_URL="http://localhost:$HONUA_PORT" GS_URL="http://localhost:$GEOSERVER_PORT"
export PGURL="postgresql://geobench@127.0.0.1:$RASTER_DB_PORT/geobench"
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

The GeoServer allocator overlay sets two malloc arenas and a 131,072-byte trim threshold. Honua admits up to 16 raster requests from the one benchmark tenant. Both application pools start at three database connections and allow six. The heavy-work overlay used for WCS, ImageServer and the queued WMS series allows a queue of 100 operations with a 30-second acquisition limit. It leaves the application’s active heavy-work slots unchanged. The k6 client timeout is 10 seconds. A request exceeding that limit fails the trial even if the server completes it later.

## GeoServer raster tile cache

GeoServer's ImageN tile cache stores intermediate images in memory. Its [memory capacity](https://docs.geoserver.org/3.0.x/en/user/configuration/image_processing/) is a fraction of JVM heap. It is independent of GeoWebCache and HTTP caching. The GeoServer 3.0.2 image reported a default of 0.5. A separate stress test found both HTTP errors and TIFFs with incorrect pixels or masks at that setting. HTTP 200 and dimensions alone could pass a bad response.

The diagnostic ran against GeoServer alone. It alternated six numeric windows and then three WMS requests selected from the imagery failures. It saved each unique response body and the status, hash and size of every reply. The audit checked each observed TIFF against the source and each PNG against its own expected rendering. The test used a dedicated host, a loopback client on the coordinator cores, the same CPU and memory limits and JVM flags, a fresh container for each setting, and an explicit restart after configuration. It tested 16 clients with 16,384 numeric and 8,192 WMS responses per setting at fractions 0.5, 0.01 and 0.000001. It then checked one client with 2,048 numeric and 1,024 WMS responses per setting at the default and the remaining candidate. Elapsed time includes the first reference request for each URL and local recording overhead. The rates exclude those reference requests from the numerator. They can show sensitivity to cache settings. Only the independent-generator suites below support comparisons with Honua.

The selection rule required a clean control at each client count. The default failed even with one client. The two smaller fractions each failed with 16 clients. We left the GeoServer default unchanged throughout the paired suites and retained the failures. Any response with invalid content disqualifies that timing. The diagnostic archive includes the scripts and source fixtures to reproduce the controls.

| Cache fraction | Clients | WCS invalid | WCS attempts/s | WMS invalid | WMS attempts/s |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0.5 | 16 | 21 | 51.09 | 1 | 82.89 |
| 0.01 | 16 | 2 | 65.47 | 0 | 87.91 |
| 0.000001 | 16 | 1 | 66.34 | 0 | 87.06 |
| 0.5 | 1 | 3 | 27.18 | 0 | 34.57 |
| 0.000001 | 1 | 0 | 29.50 | 0 | 36.27 |

At 16 clients, 10 of the 21 invalid WCS replies at the default and both failures at 0.01 were HTTP 200 TIFFs with wrong data. The other invalid WCS replies were HTTP 500 XML. The WMS failure returned HTTP 200 XML. The controls do not establish a cause.

The original four-CPU k6 calibration checked response headers and dimensions. We stopped after all five pairs because those checks could miss wrong pixels. Keep its manifest and raw files for diagnosis. Only the replacement series with per-response digests and a separate warmup for each product is eligible for timing.

### Probe zero tile cache capacity

Use a separate disposable project for each setting and client count. Prepare the pinned images and source as above, then run the [WMS setup](#wms-getmap-on-raster-imagery) through `publish.sh` with a fresh project name and receipt directory. Stop before timing. This loopback probe tests intermittent errors on six WCS products and three WMS windows. It omits the separate 600 → 256 mismatch.

Use `0.5` as the control. [GeoServer documents](https://docs.geoserver.org/3.0.x/en/user/configuration/image_processing/) a capacity strictly between zero and one. The REST endpoint in 3.0.2 accepts and persists `0.0`, which gives a zero-byte budget. Use that value only for diagnosis. The in-range candidate `0.0000001` gives 214 bytes on the specified 2 GiB heap. With a threshold of 0.75, ImageN 0.9.3 gives the cache a weight limit of 160 bytes, smaller than the overhead of a single tile. These settings limit retention. Requests still enter the tile cache code. Record the actual settings after restart.

```bash
(
  set -euo pipefail
  capacity=0.0000001  # repeat separately with 0.5 and 0.0
  clients=16          # repeat separately with 1
  out="$GEOBENCH_RASTER_RECEIPT_DIR/probe-$capacity-$clients"
  mkdir "$out"
  [[ "$GS_URL" == "http://localhost:$GEOSERVER_PORT" ]]
  settings="$GS_URL/geoserver/rest/settings"
  read_jai() {
    curl -fsS -u admin:geoserver "$settings.xml" | sed -n '/<jai>/,/<\/jai>/p'
  }
  read_jai > "$out/jai-before.xml"
  grep -Fq '<memoryCapacity>0.5</memoryCapacity>' "$out/jai-before.xml"
  if [[ "$capacity" != 0.5 ]]; then
    jai=$(sed "s|<memoryCapacity>0.5<|<memoryCapacity>$capacity<|" "$out/jai-before.xml")
    curl -fsS -u admin:geoserver -X PUT -H 'Content-Type: application/xml' \
      -d "<global>$jai</global>" "$settings"
  fi
  docker compose --profile geoserver restart --timeout 45 geoserver
  curl -fsS --retry 75 --retry-all-errors --retry-delay 2 -o /dev/null "$GS_URL/geoserver/web/"
  read_jai > "$out/jai.xml"
  python3 - "$out" "$capacity" <<'PY'
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

def settings(file):
    return {k.tag: k.text for k in ET.parse(Path(sys.argv[1]) / file).getroot()}

before, after = settings("jai-before.xml"), settings("jai.xml")
before["memoryCapacity"] = float(sys.argv[2])
after["memoryCapacity"] = float(after["memoryCapacity"])
if before != after or float(after["memoryThreshold"]) != 0.75:
    raise SystemExit("Unexpected ImageN configuration after restart")
PY
  status=0
  for track in wcs wms; do
    count=16384
    if [[ "$clients" == 1 ]]; then count=2048; fi
    if [[ "$track" == wms ]]; then count=$((count / 2)); fi
    taskset -c 0-3,8-11 python3 scripts/probe-geoserver-raster.py "$out/$track" \
      --track "$track" --source "$GEOBENCH_RASTER_PATH" --port "$GEOSERVER_PORT" \
      --clients "$clients" --count "$count" | tee "$out/$track.json" || status=1
  done
  docker compose --profile geoserver logs geoserver | gzip > "$out/server.log.gz"
  exit "$status"
)
```

Keep every probe, including its request manifest, event log, response bodies and failures. To check the saved evidence offline, repeat the Python command with `--replay` in place of `--port "$GEOSERVER_PORT"`. A clean probe cannot reinstate an invalid timing. A new configuration requires fresh preflight, generator calibration and paired measurements at all client counts. Keep those results separate from the original series.

## WCS and GeoTIFF export

The source is one 7,200 × 3,600 UInt16 band in EPSG:4326 with 0.05° pixels, nodata value 0, DEFLATE compression, 256 × 256 tiles and no overviews. During setup the adapter verifies the pinned file and calls Honua's PostGIS function `honua.insert_raster_data` to write the original cells into native blocks. The file exceeds the admin upload limit. The function also builds its standard lower-resolution blocks at factors 2, 4, 8, 16 and 32. The adapter creates no display tiles. The measured requests exclude loading time. GeoServer opens the same file through a GeoTIFF store. This compares the two complete service paths, including their storage and encoding choices.

Each aligned product repeats one fixed window. The two tracks send identical GeoServer requests for `small`, `medium` and `native256`. Honua serves them through two different endpoints. Keep the track labels and inspect both sets of checks at the same load. Count a shared window only once when describing workload coverage.

### Reproduce the small window

Use `--window-mode aligned --wcs small --export small` with the fixture above. Its upper left source pixel is at zero-based column 2,378 and row 1,178. The window spans just two columns and two rows. Its west, south, east and north bounds are `-61.1,31.0,-61.0,31.1`. Nearest-neighbor enlargement turns the values `[[1510, 1511], [1511, 1512]]` into four 128 × 128 quadrants in a 256 × 256 image. Every cell must be valid.

| Service path | Request parameters for this window |
| --- | --- |
| Honua `/ogc/services/default/wcs` | `SERVICE=WCS&VERSION=1.0.0&REQUEST=GetCoverage&COVERAGE=coverage_0&CRS=EPSG:4326&BBOX=-61.1,31.0,-61.0,31.1&WIDTH=256&HEIGHT=256&FORMAT=image/tiff` |
| Honua `/rest/services/default/ImageServer/exportImage` | `bbox=-61.1,31.0,-61.0,31.1&bboxSR=4326&imageSR=4326&size=256,256&format=tiff&f=image&interpolation=RSP_NearestNeighbor` |
| GeoServer `/geoserver/wcs` on both tracks | `SERVICE=WCS&VERSION=2.0.1&REQUEST=GetCoverage&COVERAGEID=geobench__bench_raster&SUBSET=Long(-61.1,-61.0)&SUBSET=Lat(31.0,31.1)&SCALEFACTOR=128&FORMAT=image/tiff` |

The table shows decoded query strings. GeoServer uses `SCALEFACTOR=128` because specifying output dimensions with `SCALESIZE` can shift this crop. Both services return uncompressed TIFFs here. Honua writes little-endian strips of 16 rows. GeoServer writes big-endian 16 × 16 tiles. Compare the decoded data across servers and enforce each server’s own validated byte digest during load.

This is a warm, repeated request for four source pixels. Honua disables WCS response caching, but database buffers, filesystem pages and intermediate image tiles can stay warm. The task says little about cold reads, moving windows or large-area resampling.

### Preflight and timing

Preserve both response-shape files from a short diagnostic run before timing. For each request check the returned dimensions, coordinate reference system, transform, nodata mask and decoded sample values against the aligned source window.

When an aligned TIFF decodes on the requested grid size but differs from the reference, the shape audit adds `source_difference` to the original response entry. It counts differing samples and mask cells and records observed minus expected transform coefficients in GDAL order. For a reduction by at least a factor of two, `matches_stride_2_samples_and_mask` checks whether first taking every other row and column from the top left, then resampling the reduced grid, explains the values. This diagnosis uses the same response bytes without retrying. Only the direct nearest-neighbor reference can pass.

In the saved GeoServer 3.0.2 WCS diagnostics, both `standard/large_v2.tif` and `nosub/large_v2.tif` differ from the source reference at 49,152 of 65,536 pixels. Both match the two-stage sample pattern exactly. The masks and transforms agree with the reference. This observation describes the output without identifying which reader or resampler produced it.

The following example separates this 600 → 256 downsample on both tracks. Save it as a failed diagnostic. Never infer performance from this run. If another build passes that check, include `large` on both tracks in all subsequent trials. A product that fails preflight cannot contribute a timing at any concurrency.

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

The timed series uses five paired repeats at each client count. For each product, k6 warms the exact request for 15 seconds at the smaller of the target client count and five clients. It then reserves 10 seconds to finish outstanding requests. The measured interval starts at the target concurrency and runs for 30 seconds. Another 10 seconds allows in-flight requests to finish before the next warmup. After recording a response that arrived at or after the cutoff, the client yields for 100 ms so that k6 can stop scheduling requests. This pause falls outside the measured window and HTTP latency. The audit rejects a product if more responses finish in the drain than there were clients.

For campaigns with `separate_drain` enabled, subtract responses completed at or after the cutoff from each measured product’s tagged request count and divide by 30 seconds. Include those responses in latency, delivery totals, content validation and failure checks. Exclude warmup requests. Older campaigns counted completions in the drain toward throughput. Keep those results separate. The raw k6 summary rate uses the duration of the whole multi-product trial. For a paired comparison, compute the rate ratio within each repeat and report the median of those five ratios.

The manifest links to the paired run directories. Confirm that each track declares `per_product_warmup` in `benchmark-metadata.json`. The generator receipts record the preflight hashes, k6 exit status and SHA-256 of the exported summary. Reconcile request counts, errors and HTTP failures for every `warmup_product` and measured `bbox_size` tag. A failed content check on an otherwise isolated HTTP 200 response disqualifies the corresponding product for that client count. An HTTP 500 exception also disqualifies its product. Keep other products only if every non-200 response is an explicit 500 with k6 code 1500 and a nonempty application/xml body, and the tagged totals match all failed requests. A transport error, any other status, missing evidence or an inconsistent total invalidates the pair. For the primary table apply the 16-client calibration for each product across all three loads. Check one and four clients separately in the additional table below.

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

### Independent controls for TIFF downloads

The first 16-client trials exposed invalid TIFFs and XML errors under load. Check generator capacity separately at one and four clients so each comparison has an independent control. Run both levels for every product that passed source validation. Finish and verify the preceding archive before starting each level. On the same server host, keep the same source, build, generator, trial order, warmup, drain intervals, and measurement duration. The following commands use distinct manifests and output paths. The campaign ran each level in its own copy of the same checkout.

Run the following once with `vu=1` and again with `vu=4`. Record nonzero exits and inspect the summary for each trial. A failed pair can block one or more products, so retain both sides of every control.

```bash
vu=1
name="control$vu-raster"
for cpus in 4 8; do
  measure_exports "$name-cal-$cpus-vu$vu" "$cpus" "${products[@]}" \
    --duration 30 --warmup 15 --repetitions 5 --vus "$vu"
done
python3 scripts/compare-raster-calibration.py \
  "results/$name-cal-4-vu$vu-summary.json" "results/$name-cal-8-vu$vu-summary.json" \
  --output "results/$name-calibration-vu$vu.json"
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

Keep the original PNGs and `oracles.json` for preflight and each run. Every timed moving run also writes `moving-bodies.bin` on the coordinator after each block. It contains the successful measured PNGs, once per SHA-256 in first-seen order in `attempts.csv.gz`. Keep these files together for all measurements and calibrations. The [full-suite verifier](full-suite.md#checking-wms-imagery) uses the request numbers, lengths and hashes to check the original pixels for every window. Earlier moving evidence without these images is diagnostic only.

Allow space for up to 92,160 moving responses in the measurement and 245,760 per 4,096-attempt calibration, before deduplication. For the three client counts and two generator CPU budgets that totals 1,566,720 responses, about 7.5 GiB if each is a distinct 5 KiB PNG. Use observed response sizes when budgeting for archives, retries and private failure records.

```bash
calibrate_imagery() {
  local prefix=$1 mode=$2 attempts=$3 clients=$4 suffix=""
  shift 4
  if [[ "$clients" != 16 ]]; then suffix="-vu$clients"; fi
  for cpus in 4 8; do
    measure_imagery "${prefix}$mode-cal-$cpus$suffix" "$cpus" "$attempts" --clients "$clients" "$@"
  done
  python3 scripts/compare-raster-calibration.py \
    "$GEOBENCH_RASTER_RECEIPT_DIR/${prefix}$mode-cal-4$suffix/summary.json" \
    "$GEOBENCH_RASTER_RECEIPT_DIR/${prefix}$mode-cal-8$suffix/summary.json" \
    --output "$GEOBENCH_RASTER_RECEIPT_DIR/${prefix}$mode-calibration$suffix.json"
}
calibrate_imagery "" fixed 512 16
measure_imagery fixed 8 512 --clients 1 4 16
calibrate_imagery "" moving 512 16 --moving
measure_imagery moving 8 512 --clients 1 4 16 --moving
```

A follow-up calibration can use longer blocks across the entire matrix if the short trials show substantial p95 variation. Retain all original results. Use one complete calibration series for a report and disclose any failures from either series.

```bash
export GEOBENCH_RASTER_RECEIPT_DIR="$HOME/extended-imagery"
calibrate_imagery "" fixed 4096 16 --retain-failed-bodies
calibrate_imagery "" moving 4096 16 --moving --retain-failed-bodies
```

The extended trials save failed response bodies under `failed-bodies/<SHA256>.body` after each timed block. Match them to the hashes in `attempts.csv.gz`. Treat them as private until reviewed for sensitive service details.

### WMS with a bounded queue

The first WMS moving-window series returned two 388-byte HTTP 200 responses that failed PNG validation. Honua logged a concurrency rejection for each `wms.getmap` at the same time. Keep the original series and longer calibration as diagnostics. To repeat all WMS measurements with the same heavy-work queue as WCS and ImageServer, apply the queue overlay on the original WMS stack. It sets `Limits__HeavyWork__MaxQueuedOperations=100` and `Limits__HeavyWork__AcquireTimeoutMs=30000`. The limit of eight active operations, 16 requests per tenant and six database connections remains unchanged.

Start after both previous series finish. Restart both servers to clear process state and preserve the published style and coverage. Run preflight again, then calibrate every product on 4 and 8 generator CPUs with 4,096 attempts per block. Measure all client counts with 512 attempts per block. Treat any failed calibration or measurement as ineligible for that comparison. Do not substitute an earlier run of the same product.

```bash
export GEOBENCH_RASTER_RECEIPT_DIR="$HOME/queued-imagery"
mkdir -p "$GEOBENCH_RASTER_RECEIPT_DIR"
export COMPOSE_FILE="$COMPOSE_FILE:$PWD/config/docker-compose.raster-queue.yml"
docker compose --profile honua up -d --no-deps --wait --wait-timeout 180 honua
docker compose --profile geoserver restart --timeout 45 geoserver
curl -fsS --retry 75 --retry-all-errors --retry-delay 2 -o /dev/null "$GS_URL/geoserver/web/"
curl -fsS -u admin:geoserver "$GS_URL/geoserver/rest/settings.xml" \
  | sed -n '/<jai>/,/<\/jai>/p' > "$GEOBENCH_RASTER_RECEIPT_DIR/jai.xml"
test -s "$GEOBENCH_RASTER_RECEIPT_DIR/jai.xml"
measure_imagery preflight 4 512 --clients 1 4 16 --preflight-only
calibrate_imagery "" fixed 4096 16 --retain-failed-bodies
measure_imagery fixed 8 512 --clients 1 4 16 --retain-failed-bodies
calibrate_imagery "" moving 4096 16 --moving --retain-failed-bodies
measure_imagery moving 8 512 --clients 1 4 16 --moving --retain-failed-bodies
```

### Independent controls for queued WMS

After the queued measurements, run the same calibration for each lower client count. Use the same running services, settings, raster publication, generator and verification rules. Check that both container IDs and start times match the queued measurements and that the GeoServer cache settings are unchanged. Retain all failed bodies. Run this once with `vu=1` and again with `vu=4`, verifying the previous archive before each run.

```bash
vu=1
export GEOBENCH_RASTER_RECEIPT_DIR="$HOME/control$vu-imagery"
mkdir "$GEOBENCH_RASTER_RECEIPT_DIR"
calibrate_imagery "" fixed 4096 "$vu" --retain-failed-bodies
calibrate_imagery "" moving 4096 "$vu" --moving --retain-failed-bodies
```

## Review and cleanup

For each product and client count, compare the four-CPU and eight-CPU generator trials. On each server, the absolute change in median throughput and median p95 latency relative to the four-CPU run must each stay within 5%. Use the 16-client control for the primary table and the matching lower-load control for each additional row. A failure at 16 clients still disqualifies the primary comparison at every load even if a lower load passes.

Review both tables together. When a primary result passes but the extra control at its own client count fails, retain the timing for diagnosis only. Apply the same caution when a different track uses the identical GeoServer URL at the same client count and fails a check. An exclusion in one track does not establish which server caused the problem. Inspect the individual response checks. Avoid counting repeated GeoServer requests as independent results.

Use the integer k6 counters for failures. Their sum must match the request count exactly. A fractional rate can differ from the calculated fraction by one adjacent floating-point value. Rates of zero and one must match exactly.

In the one-client GeoTIFF control, k6 recorded one failed warmup request out of 569 for the GeoServer 512-pixel export. Its decimal rate rounded one step above the calculated fraction. The original verifier rejected the whole pair. We kept the original files and regenerated both summaries and the calibration report from the archived measurements using `summarize-raster-pairs.py` and `compare-raster-calibration.py`. The failed request still excludes that product. The verifier checks the regenerated files against the raw counts.

Keep every command’s exit status, the raw run directories, manifests, summaries, calibration reports and original source digest. The WMS directories include per-attempt CSV files, block order, generator identity, image samples and oracle reports. The export directories include the full k6 logs, generator receipts, response samples and server metadata.

Archive and verify these records before removing the disposable Compose volumes. On the imagery host, in the same isolated project, run `docker compose --profile honua --profile geoserver down -v`. Release the temporary instances and campaign-specific resources through the AWS campaign owner.
