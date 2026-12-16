# WMS GetMap on the GeoBench raster

This local replay compares PNG maps at native resolution (256 and 512 pixels),
magnification (100 → 256), reduction (512 → 256) and reprojection (Web Mercator).
It uses the same 7200 × 3600 UInt16 coverage as the unmasked WCS comparison.
Honua reads native PostGIS blocks. GeoServer reads the original GeoTIFF.

For a Native AOT run with a separate load generator, follow the
[isolated AWS raster procedure](../../../../docs/isolated-raster-campaign.md).

## Setup

Run from the repository root. Use Python 3.11 or newer, preferably in an
isolated environment without the optional `osgeo` bindings. The reference
TIFF was produced using Rasterio 1.5.2 and NumPy 2.5.5 on Python 3.12.
Install Pillow for PNG validation. Use the [raster fixture instructions](../raster-window/README.md#fixture)
through KMS setup, including a new Compose project, unused localhost ports,
the generated source file, and the private KMS environment. Use a managed Honua
build with PostGIS and WMS support. Set the three image variables below to
the pinned builds under test. The replay records the running image IDs and
Honua source revision in `summary.json`. Check them against your intended builds.

```bash
set -e
echo '24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b  bench_raster.tif' | (cd "$RASTER_STATE" && sha256sum -c -)
export HONUA_IMAGE="${HONUA_IMAGE:?Set the Honua image}"
export POSTGIS_IMAGE="${POSTGIS_IMAGE:?Set the PostGIS image}"
export GEOSERVER_IMAGE="${GEOSERVER_IMAGE:?Set the GeoServer image}"
export GEOBENCH_RASTER_RECEIPT_DIR="$RASTER_STATE"
python3 data/small/generate.py
follow="$PWD/scripts/honua-performance/follow-up"
export COMPOSE_FILE="$PWD/docker-compose.yml:$follow/raster-window/compose.yml:$PWD/config/docker-compose.raster-allocator.yml:$follow/raster-cross-product/compose.yml"
export COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PATH_SEPARATOR=:
export GEOSERVER_PORT=38689
export HONUA_URL="http://localhost:$HONUA_PORT" GS_URL="http://localhost:$GEOSERVER_PORT"
export PGURL="postgresql://geobench:geobench_pass@127.0.0.1:$RASTER_DB_PORT/geobench"
export HONUA_STORAGE_PROFILE=source HONUA_COLLECTION_ID=1 GEOBENCH_RASTER_ENABLED=1
export HONUA_MAX_CONCURRENT_QUERIES=6 HONUA_MAX_CONNECTION_POOL_SIZE=6 HONUA_MIN_CONNECTION_POOL_SIZE=3
export HONUA_ADAPTIVE_ADMISSION_ENABLED=false HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED=false
export GEOSERVER_EXTRA_JAVA_OPTS="-Xms2g -Xmx2g -XX:+UseG1GC"
export GEOSERVER_INSTALL_EXTENSIONS=false GEOSERVER_MAX_CONNECTIONS=6 GEOSERVER_MIN_CONNECTIONS=3
export GEOSERVER_PREPARED_STATEMENTS=true
export GEOBENCH_TESTS="cog-export wms-getmap wms-reprojection"
docker compose --profile honua --profile geoserver up -d --wait --wait-timeout 240 postgis-honua postgis-geoserver
docker compose --profile honua --profile geoserver up -d --wait --wait-timeout 240 honua geoserver
bash adapters/honua/setup.sh
bash adapters/geoserver/setup.sh
```

The `cog-export` provisioning flag loads the shared source and skips Honua's
WCS capabilities check. The GeoServer adapter still checks GetCoverage.
Only WMS requests are timed. If running point tests on
this stack, complete them before switching to raster.

## Publish and replay

Use a disposable project only. Run the publication step once. It installs
a grayscale ramp on GeoServer with a transparent stop for NoData (0), black
at 1, mid-gray at 1024 and white at 2047. On Honua, importing the coverage leaves
the active WMS resource as a feature dataset. The fixture SQL verifies the
source digest, 435 native blocks, absence of presentation tiles and graph
shape, then activates a new raster metadata revision
on layer 1. It retains the previous revision. This depends on the Honua
metadata v2 schema and only supports the single source layer fixture.

```bash
bash "$follow/wms-raster/publish.sh"
python3 scripts/replay-wms-raster.py --source "$GEOBENCH_RASTER_PATH" \
  --output "$RASTER_STATE/wms" --project "$COMPOSE_PROJECT_NAME" \
  --honua "$HONUA_URL" --geoserver "$GS_URL" --repeats 4 --attempts 32
```

## Reading the results

Both servers should render opaque grayscale maps. The GeoServer request specifies
bilinear interpolation. The independent check derives expected intensities
from the generator's row and column formula at output pixel centers. Each
pixel must be within two levels on the 0–255 scale. These smooth windows
avoid the source's wraparound edges. They check registration and the
grayscale stretch, but cannot distinguish every interpolation algorithm.

An additional untimed `edge_control` crosses a sharp transition from 2047
to 1. The check interpolates the original samples across that transition
before applying the display stretch. Neither value represents missing data.
Inspect the alpha and intensity errors in `oracles.json` separately. A failed
control limits conclusions about interpolation and transparency even when
all five smooth windows qualify for timing.

The replay saves both images and records their checks in `oracles.json`. It skips
a timed window if either image fails. Each client warms a persistent HTTP connection
before a synchronized block. In the default fixed-window mode, each response
must match the verified PNG hash for its server after timing. See `attempts.csv.gz` for individual requests and
`blocks.json` for rates and nearest-rank p95. `summary.json` includes paired
throughput ratios only for complete, error-free comparisons on stable
resources. This workload uses a 2 GiB G1 heap for GeoServer. Concurrent
reprojections can exhaust a smaller heap even when the container stays up.
The replay checks both applications' logs for memory failures during the run
and withholds all ratios if it finds one. It exits nonzero if any timed
comparison fails.

To measure panning, run the same command with `--moving` and a new output
directory. Warm-up still uses the base window. Measured requests pan west
and north within each smooth region. Both servers receive the same sequence
of distinct windows for each product. The driver records their offsets in
`blocks.json` and checks every returned PNG against its own expected pixel
values after timing. The same opacity and error thresholds apply in both modes.
Report fixed and moving results separately. Neither measures cold caches.

When finished, remove
the disposable stack with `docker compose --profile honua --profile geoserver down -v`
and clean up its private test KMS.
