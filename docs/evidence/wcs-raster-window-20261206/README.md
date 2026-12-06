# Single-raster WCS GetCoverage on PostgreSQL 17

This experiment compares Honua `99531f8e44a309934fee865534e728f8b60ea769` with `4d0cb9373562d098973dab3d9512f7f77c4d9230`. The candidate changes two projections in the single-raster SQL emitted by `PostgresRasterStore.ExportImageAsync`. One retains the result of selecting, clipping and assembling a native block window. The other retains the rendered raster before the final result projects its encoded pixels, dimensions, CRS and extent. Both use `OFFSET 0` to prevent PostgreSQL from inlining those subqueries.

The source is a 7,200 × 3,600 single-band UInt16 GeoTIFF in EPSG:4326 with NoData 0. Its native Honua import produced 435 native blocks and five overview levels. The public WCS endpoint served coverage `coverage_0`. The request fixture uses a deterministic source with SHA-256 `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. Both applications share this dedicated PostgreSQL database and run sequentially. [Setup, source generation and replay](../../../scripts/honua-performance/follow-up/raster-window/README.md)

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
