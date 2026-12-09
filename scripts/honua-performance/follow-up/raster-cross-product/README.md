# Retained-stack TIFF comparison

This closed-loop replay measures four numeric TIFF products at one and four
concurrent HTTP/1.1 clients on the same 0.05° source raster. The WCS products
read 100×100 and 256×256 native cells into 256×256 outputs. Export reads
100×100 into 512×512 and 256×256 into 256×256. Honua serves WCS 1.0 and
ImageServer exportImage. GeoServer uses WCS 2.0.1 for both product families.
Each request specifies nearest-neighbor interpolation and a fixed extent.
Response caches must be disabled. The database, application and OS may retain
their usual warmed pages and metadata.

The script starts a fresh, isolated GeoServer GeoTIFF store. Set
`GEOBENCH_RASTER_PATH` to the input file and point `HONUA_URL`,
`HONUA_CONTAINER`, and `HONUA_DB` at a dedicated native-block Honua fixture
with that same coverage at `coverage_0` / `default/ImageServer`.
`HONUA_REVISION` and `HONUA_IMAGE_ID` must match the running application.
`RASTER_RESULTS` must be a previously unused output directory. Use a Python
environment with Rasterio and NumPy, and run the following under the host's
exclusive benchmark reservation:

```sh
scripts/honua-performance/follow-up/raster-cross-product/run.sh
```

The runner checks source SHA-256, nearest resampled samples, validity masks,
dimensions, CRS, geotransform and a separate native 64×64 endpoint control.
It checks immutable images, equal 4 CPU / 4 GiB per service and per dedicated
PostGIS, matching PG options, fixed Honua admission, source pool 6/3, and
GeoServer's bounded JVM/allocator profile. Honua reads PostGIS native blocks.
GeoServer's GeoTIFF raster is file-backed.

Each client makes two warm requests on its own connection before each block.
Clients synchronize and perform 32 measured requests per arm and block. Four
repeats rotate product order, switch pressure order, and give each arm two
first positions in every product/pressure cell. All response hashes are
checked after timing the block. If an encoding changes, the decoded pixels
and georeferencing must match the audited response.

`attempts.csv.gz` preserves all warm and timed status codes, errors, response
sizes and hashes, header and full-body durations, and relative monotonic
start/end times within the block. Header time ends when Python finishes reading
the headers. The longer k6 campaign reports its own TTFB. `blocks.json`
contains completed and attempted counts, nearest-rank p95 for successful
responses and successful requests per second over the full block wall time.
`summary.json` gives per-cell block median/range and paired H/G ratios only
with all four repeats, all successful warm and measured requests, validated
products and stable resource configuration. With 32 attempts, block p95 is
the second largest observation. This compact replay measures fixed-window,
warm, finite-count bursts on a retained Honua source and fresh GeoServer
store. The longer k6 matrix covers sustained load and a different warm-up
history.

## Merged trunk check

Diagnostic rerun on a shared laptop, 9 Dec 2026, after the block-sampling path
merged (honua-server #10701). Honua image
`sha256:1a1895b0dd42356bccd94fa76540cf080ac4b133c01633598b3f5729d44da1b0`
(revision de242ba), GeoServer 3.0.2
`sha256:08c9f71d5daaf597d73329b792236a205cbd4847bf434d19250ea96c0b735bb0`.
Three runs of four repeats, 32 requests per block; median and range over 12
blocks at four clients. All 6,144 measured responses verified against the
source raster.

| Product, four clients | Honua req/s | Honua p95 ms | GeoServer req/s | GeoServer p95 ms | Paired ratio |
|---|---:|---:|---:|---:|---:|
| ImageServer export, native 256×256 | 535 [394–727] | 12.6 | 96 [80–158] | 67.5 | 5.0× [3.8–6.8] |
| WCS, native 256×256 | 466 [360–559] | 16.0 | 82 [68–144] | 81.6 | 5.4× [3.9–7.6] |
| ImageServer export, 100×100 to 512×512 | 561 [436–632] | 13.0 | 51 [35–67] | 143.7 | 10.9× [8.4–13.7] |
| WCS, 100×100 to 256×256 | 796 [397–976] | 8.2 | 99 [71–154] | 66.1 | 7.6× [5.0–11.7] |

Honua had higher throughput in every pair at one and four clients (lowest pair
3.1×), and the same against 3.0.1. A separate probe showed every request of all
four products served by block reads with no PostGIS export statement. The
fixture is the 7 Dec database copied and migrated by trunk (features table
moved to the `honua` schema by hand, contract migrations 251, 252 and 260
approved), so the stored layout differs from the 7 Dec runs. The host was
shared, so absolute figures are not comparable with other runs; the paired
ratios are.

