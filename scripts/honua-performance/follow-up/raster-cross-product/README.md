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
