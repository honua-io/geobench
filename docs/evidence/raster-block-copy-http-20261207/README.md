# Native raster windows copied from stored blocks

Copying stored block samples into the response took Honua's native 256 × 256 window from 23 to 217 verified requests/s at four clients, a median 9.4× paired gain on ImageServer export and 9.3× on WCS. p95 fell from about 220 ms to 27 ms. Honua was faster than GeoServer 3.0.1 in all twelve native pairs, by a median 5.2× on export and 5.5× on WCS. The two resampled controls still use the PostGIS pipeline and stayed at about half of GeoServer's throughput. All 2,304 measured responses and 576 warmups matched the source raster. [Summary and container receipts](summary.json) · [Request data](attempts.csv.gz) · [Per-block timings and SQL counters](blocks.json.gz)

| Product, four clients | Server | Verified req/s, median [range] | p95 ms, median [range] |
| --- | --- | ---: | ---: |
| ImageServer export, native 256 × 256 | Honua control | 23.1 [22.3–25.1] | 217.8 [194.9–228.8] |
| | Honua block copy | 216.9 [166.7–267.0] | 27.1 [23.6–30.7] |
| | GeoServer 3.0.1 | 44.1 [34.8–63.4] | 148.6 [83.7–321.5] |
| WCS, native 256 × 256 | Honua control | 22.3 [18.3–28.2] | 227.1 [173.3–281.8] |
| | Honua block copy | 218.7 [170.3–264.8] | 27.5 [23.0–37.2] |
| | GeoServer 3.0.1 | 33.2 [28.7–53.6] | 174.3 [92.9–398.7] |
| ImageServer export, 100 × 100 cells to 512 × 512 | Honua control | 10.9 [9.3–11.1] | 479.4 [438.8–518.5] |
| | Honua block copy | 11.6 [11.0–13.1] | 425.2 [384.4–459.6] |
| | GeoServer 3.0.1 | 21.1 [16.7–33.1] | 279.7 [162.4–384.7] |
| WCS, 100 × 100 cells to 256 × 256 | Honua control | 23.6 [18.6–27.0] | 227.6 [195.6–289.3] |
| | Honua block copy | 22.7 [18.3–30.0] | 218.4 [164.7–295.8] |
| | GeoServer 3.0.1 | 45.0 [27.2–52.3] | 123.5 [98.0–188.6] |

| Product | Block copy over control, throughput per pair | Block copy over GeoServer, throughput per pair |
| --- | --- | --- |
| ImageServer export, native | 10.99×, 7.18×, 9.09×, 9.60×, 9.58×, 9.16× | 5.97×, 3.83×, 4.54×, 5.82×, 6.31×, 3.63× |
| WCS, native | 8.44×, 9.31×, 7.75×, 13.89×, 10.00×, 9.34× | 6.43×, 4.99×, 5.06×, 4.94×, 7.36×, 5.93× |
| ImageServer export, resampled | 1.19×, 1.12×, 1.18×, 1.04×, 1.19×, 1.09× | 0.66×, 0.74×, 0.55×, 0.51×, 0.45×, 0.36× |
| WCS, resampled | 1.08×, 1.18×, 0.94×, 0.99×, 1.05×, 0.80× | 1.08×, 0.81×, 0.48×, 0.46×, 0.43×, 0.40× |

This is a warm loopback diagnostic on a host shared with the load generator and other work. It measures decoded window exports. The earlier milestone of 63.8 verified rasters/s on a calibrated, separately hosted load generator still needs that run.

## PostGIS work

| Product | Arm | Raster SQL ms/request | Statement |
| --- | --- | ---: | --- |
| ImageServer export, native | Control | 141.71 | Union, clip, warp, frame and encode in PostGIS |
| ImageServer export, native | Block copy | 5.77 | Read the intersecting blocks |
| WCS, native | Control | 150.33 | Union, clip, warp, frame and encode in PostGIS |
| WCS, native | Block copy | 5.95 | Read the intersecting blocks |
| ImageServer export, resampled | Block copy | 0.22 + 299.24 | Declined block read, then the PostGIS pipeline |
| WCS, resampled | Block copy | 0.21 + 131.81 | Declined block read, then the PostGIS pipeline |

Every native block-copy window ran the block read once per request and never ran the PostGIS export. Every control window and every resampled window ran the PostGIS export once per request. On a resampled request the candidate first asks for native blocks, receives none because the cell size differs, and falls back. That declined read cost 0.2 ms. ImageServer raster selection took 1.1 ms per request in both builds.

## Correctness

The audit decoded each product from all three servers and compared it with the same window of the source GeoTIFF. The products agree on CRS, affine grid, dimensions, valid samples and mask. Three further windows were requested from both Honua builds and compared with the source.

- A window across an interior block seam returned all 65,536 valid samples.
- A window at the south-east source corner returned all 65,536 valid samples.
- A window extending past the south-east corner returned its 16,384 valid samples and masked the other 49,152 cells.

Each running Honua image matched every file in its own Release publish.

## What changed

The control is Honua Server `5d26b13bed030165d35c8509baaad7ce31d1f712`, which clips native blocks before mosaicking and omits band NoData from export selection. The candidate is `01518103c15a449d2a5a7e41d6e577d34d30a226` on branch `perf/raster-managed-native-window`.

The candidate serves a framed TIFF directly from stored blocks when the request is an uncompressed, nearest-neighbour, rectangular window in the coverage CRS at its native cell size and on its grid, and the coverage is a single north-up integer band with a declared NoData value. One statement returns the grid, the EPSG identity and the raw blocks that meet the window. The server copies the overlapping rows, fills uncovered cells with NoData and writes an uncompressed GeoTIFF. Any other request, coverage or block layout takes the existing PostGIS pipeline.

Honua serves the checksummed unsigned 16-bit source from PostGIS. GeoServer 3.0.1 reads the same file through its GeoTIFF coverage store and answers both comparisons through WCS. The source SHA-256 is `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. Each service and database had four CPUs and 4 GiB. Honua ran with exact response caching disabled and fixed database admission at six. Both Honua builds used the same warm PostgreSQL instance in succession.

Six repetitions cover every ordering of the three arms, and the product order alternates. Each block opens four persistent connections, warms each with two requests and then sends eight measured requests per connection. Throughput counts complete responses that match the source-verified product.

## Reproduction

Provision the stack as described for the [guarded native comparison](../raster-guarded-native-http-20261207/README.md), using the two revisions above, then pass both publishes and all running services to the replay.

```bash
uv run --no-project --with rasterio --with numpy \
  python scripts/replay-block-copy-raster-export.py \
  --source "$RASTER_SOURCE" --output results/block-copy-http \
  --baseline "$CONTROL_URL" --baseline-container "$CONTROL_CONTAINER" \
  --baseline-publish "$CONTROL_PUBLISH" --baseline-revision "$CONTROL_REVISION" \
  --candidate "$CANDIDATE_URL" --candidate-container "$CANDIDATE_CONTAINER" \
  --candidate-publish "$CANDIDATE_PUBLISH" --candidate-revision "$CANDIDATE_REVISION" \
  --db "$HONUA_DB_CONTAINER" \
  --geoserver "$GEOSERVER_URL" --geoserver-container "$GEOSERVER_CONTAINER" --geoserver-db "$GEOSERVER_DB_CONTAINER"
```

The replay checks container identities, release file hashes, resource limits, source pixels and masks, and the SQL statements each block ran.
