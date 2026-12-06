# Single-raster WCS GetCoverage on PostgreSQL 17

This experiment compares Honua `99531f8e44a309934fee865534e728f8b60ea769` with `4d0cb9373562d098973dab3d9512f7f77c4d9230`. The candidate changes two projections in the single-raster SQL emitted by `PostgresRasterStore.ExportImageAsync`. One retains the result of selecting, clipping and assembling a native block window. The other retains the rendered raster before the final result projects its encoded pixels, dimensions, CRS and extent. Both use `OFFSET 0` to prevent PostgreSQL from inlining those subqueries.

The source is a 7,200 × 3,600 single-band UInt16 GeoTIFF in EPSG:4326 with NoData 0. Its native Honua import produced 435 native blocks and five overview levels. The public WCS endpoint served coverage `coverage_0`. The request fixture uses a deterministic source with SHA-256 `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. Both applications share this dedicated PostgreSQL database and run sequentially. [Setup, source generation and replay](../../../scripts/honua-performance/follow-up/raster-window/README.md)

## HTTP comparison

The timed workload rotated five 256 × 256 WCS 1.0 GetCoverage requests in EPSG:4326 with two clients on persistent HTTP connections. Each arm served ten warmup requests and 80 measured requests per block, with 16 measured responses per shape. The order was baseline/candidate, candidate/baseline, then baseline/candidate. Throughput uses elapsed wall time for each block. Block p95 uses nearest rank across all 80 requests. Within a shape, the same rule reports the maximum of its 16 requests. The projected shape was checked separately against source pixels and the PostgreSQL plan.

Both servers used the managed Release build for the source revision, four CPUs, 4 GiB memory and a fixed six-connection database admission limit. Exact response caching was disabled. Every timed request verified HTTP 200, the GeoTIFF content type and the full payload digest against the independent source check. SQL counts are measured after warmup and before diagnostics. Each measured request must have exactly one primary metadata lookup and one raster export. [Replay implementation](../../../scripts/honua-performance/follow-up/raster-window/replay_http.py)

The following values give the median of the three blocks and their range. The last column gives the median and range of the within-pair percentage change. All 480 measured and 60 warmup requests passed. Each measured block recorded 80 metadata lookups and 80 exports. [Request timings and database windows](http-blocks.json.gz) · [Independent source comparisons](oracles.json) · [Fixture](fixture.json) · [Image and resource settings](resources.json)

| Measure | Baseline | Candidate | Paired change |
| --- | ---: | ---: | ---: |
| All shapes, p95 ms | 5887.1 (5688.6–5919.3) | 427.0 (395.6–584.8) | -92.5 (-93.3–-90.1)% |
| Completed requests/s | 0.39 (0.39–0.41) | 7.29 (5.58–7.61) | 1686.1 (1345.9–1840.6)% |
| 0.1°, p95 ms | 5727.7 (5264.5–5827.7) | 331.2 (317.6–584.8) | -94.0 (-94.2–-90.0)% |
| 5°, p95 ms | 5214.4 (5027.8–5715.0) | 291.7 (290.1–525.8) | -94.2 (-94.4–-90.8)% |
| 30°, p95 ms | 6076.6 (6072.8–6331.4) | 667.1 (480.2–780.4) | -89.0 (-92.1–-87.7)% |
| Source-grid aligned, p95 ms | 5738.5 (5371.5–5841.8) | 296.8 (255.9–559.1) | -94.8 (-95.2–-90.4)% |
| North-edge padding, p95 ms | 5230.8 (4855.5–5249.3) | 211.0 (201.1–448.9) | -95.7 (-96.2–-91.4)% |

| Database measure per measured HTTP request | Baseline | Candidate | Paired change |
| --- | ---: | ---: | ---: |
| Export execution, ms | 4916.1 (4690.4–4965.3) | 149.9 (143.5–191.4) | -96.8 (-97.1–-96.1)% |
| Export shared block hits + reads | 255.2 (255.0–258.6) | 51.5 (45.8–53.7) | -80.1 (-82.1–-78.9)% |
| Primary metadata execution, ms | 107.5 (105.5–111.4) | 104.7 (104.0–138.4) | -0.8 (-3.2–24.3)% |
| Primary metadata shared block hits + reads | 19732.8 (19730.2–19733.0) | 19730.5 (19730.0–19736.4) | -0.0 (-0.0–0.0)% |
| Native block table incl. indexes + TOAST, accesses | 136.8 (136.8–136.8) | 22.8 (22.7–23.3) | -83.3 (-83.4–-83.0)% |
| Whole raster TOAST, hits + reads | 19526.0 (19526.0–19526.0) | 19496.0 (19008.9–19983.2) | -0.2 (-2.6–2.3)% |

Relation counters cover all activity on the dedicated database within the sampling window and may lag a PostgreSQL backend's updates. Statement counters isolate the export and primary lookup. Every measured export had zero temporary reads and writes. A preliminary pair used a SQL selector that missed the candidate's PREPARE representative. Its 160 verified HTTP results are separate from these six blocks. [Preliminary pair](initial-http-only-diagnostic.json.gz) · [Unrounded summary](summary.json)

The candidate improved p95 in every measured pair and every request shape. Retain the two projection changes for this single-raster path and verify them on other PostgreSQL versions and multiband production data before generalizing. Multi-raster mosaics, ten-client saturation and cross-server differences require separate measurements.

## PostgreSQL execution

Median execution time in milliseconds across three fresh-backend EXPLAIN ANALYZE repetitions after warmup. Each window uses the actual HTTP handler's typed SQL and parameters. The frame-only and window-only variants isolate the two changes. Every variant returned the same encoded payload digest and eight raster metadata values for each window.

| 256 × 256 output | Baseline | Window once | Frame once | Both | Native block row visits, baseline → both |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0.1° native CRS | 3,811 | 3,147 | 261 | 171 | 6 → 1 |
| 5° native CRS | 3,822 | 3,057 | 295 | 147 | 12 → 2 |
| 30° native CRS | 4,190 | 2,785 | 1,001 | 262 | 72 → 12 |
| Source-grid aligned, 12.8° | 3,700 | 3,210 | 550 | 182 | 24 → 4 |
| North-edge padding, 4° | 3,635 | 2,684 | 217 | 107 | 6 → 1 |
| 5° to EPSG:3857 | 3,803 | 2,868 | 347 | 162 | 12 → 2 |

The candidate plans reduced native readers from six to one per export and canvas clips from nine to one. Each eligible block was read once. The aligned HTTP window still used the canvas because clipping includes a one-cell halo. All six comparisons had zero temporary blocks read or written. PostgreSQL compiled 440 JIT functions in the baseline and 67 in the candidate. EXPLAIN execution times include JIT work. [96 plan observations](plan-samples.json.gz) · [24 representative warmup plans](plans.json.gz) · [SQL output signatures](sql-signatures.json.gz)

The small candidate plan estimates 1,000 rows from `generate_series` over band numbers and 1,000 rows per call to `ST_BandMetadata`. The canvas sorts an estimated 1,000,000 rows and actually sorts one. That sort accounts for an estimated cost of 176,859 within the root estimate of 177,223. The query therefore still crosses the database's 100,000 JIT threshold on this single-band window.

A session-local control changed JIT for the same captured candidate SQL on fresh backends. Median execution times with the database default and with JIT disabled were small 184.5 to 93.7 ms, projected 158.5 to 79.5 ms. The encoded outputs and all eight grid metadata fields matched. Both arms of the public HTTP experiment retained the database default. [Session-local JIT control](jit-control.json)

An independent rasterio oracle checked the transform, CRS, dimensions, pixel type, NoData, all pixel values and every validity mask against the original GeoTIFF. The padded request contained 32,768 NoData cells. The projected request returned its expected EPSG:3857 grid.

## Primary coverage metadata

GetCoverage also reads primary raster metadata before exporting its window. The export change leaves that separate lookup intact. On the single-band fixture, three alternative SQL statements returned identical values in every column, including NoData, extent and affine transform. Each ran once for warmup and four times in rotating order.

| Metadata lookup | Warm pooled backend median, ms (range) | Fresh backend median, ms | Source raster TOAST hits per fresh execution |
| --- | ---: | ---: | ---: |
| Current SQL | 114.86 (97.98–135.78) | 336.79 | 19,490 |
| One native block's stored band metadata | 1.18 (1.03–1.27) | 269.71 | 11 |
| Source raster, one ordered ST_BandMetadata call | 33.94 (31.58–48.44) | 304.45 | 6,503 |
| Source raster, skip uniformity scan for a single band | 37.36 (32.99–45.82) | 277.54 | 6,504 |

The fresh backend measurements include PostGIS initialization. Reading only grid metadata on a fresh backend took 278.47 ms and 10 source TOAST hits. The warm pooled pass separates the source reads from that startup cost. These results motivate testing the source-only single-band shortcut at the HTTP boundary. Using a block as metadata authority would additionally depend on the configured block table and its synchronization with the source. [Raw metadata rows and relation counters](metadata-controls.json)

## Additional grid, interpolation and storage controls

Six additional public WCS responses had identical TIFF bytes, pixels, masks and grid metadata on both builds. Identity resolution, a single output cell and aligned nearest-neighbor resampling matched rasterio exactly. The aligned bilinear result differed by one value unit in 80 of 3,135 cells with equal masks. Both builds snapped the off-grid request to a larger source-cell-aligned envelope. Compared with resampling the full source on the returned grid, both had 327 mask differences. Nearest had 327 differing pixel values and bilinear had 395. The off-grid results establish revision parity and identify an existing source-parity discrepancy; they are excluded from the six source-verified workload windows. [Request parameters, returned grids and per-arm source comparisons](controls.json)

An isolated 256 × 256 native-block request took the exact-frame branch on both builds, with zero canvas-clip loops and equal output signatures. In a rolled-back transaction both export statements returned zero rows after removal of the 435 native blocks, even though sampling the stored whole raster still returned value 39. Rolling back restored all 435 blocks. Fresh-backend counters for the small export showed 36 whole-raster TOAST hits before the change and six after. The original primary metadata query alone recorded 19,490 hits. A single band NoData accessor recorded 6,493, compared with one hit for the SRID header. [Plans, storage counters and rollback control](controls.json)
