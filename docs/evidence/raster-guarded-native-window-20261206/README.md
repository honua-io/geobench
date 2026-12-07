# Guarded native-block clipping after the empty-window fix

A native-resolution 256 × 256 window was faster in all 12 paired PostGIS executions. Median execution time fell from 179.1 to 115.8 ms. Smaller and larger source windows showed less consistent gains, and the guarded query touched more shared buffers in every case. The native256 result supports building a guarded candidate for an HTTP A/B comparison against the corrected Honua baseline. The server commit covers empty-window correctness. The block-clipping change remains an SQL experiment. [Raw timings and output signatures](paired.json.gz) · [Server fix and tests](https://github.com/honua-io/honua-server/commit/5703941523ba8a326a1ed1b68f87faf655355110)

| Source window in degrees | Output pixels | Baseline median ms | Guarded median ms | Median paired change | Pairs faster | Median shared hits, baseline → guarded |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Native256, 12.8 × 12.8 | 256 × 256 | 179.1 | 115.8 | −28.2% | 12/12 | 49 → 147 |
| Hd512, 5 × 5 | 512 × 512 | 182.4 | 178.6 | −10.0% | 7/12 | 41 → 91 |
| Small, 0.1 × 0.1 | 256 × 256 | 140.8 | 119.6 | −11.1% | 8/12 | 37 → 63 |
| Large, 30 × 30 | 256 × 256 | 356.5 | 317.2 | −10.0% | 8/12 | 70 → 292 |

The paired percentage is the median of the 12 guarded-to-baseline time ratios, minus one. The two median time columns each summarize an arm separately. Every measured plan recorded zero shared block reads and zero temporary reads and writes. Shared hits count accesses to cached buffers and can include repeated accesses. These measurements cover a single warm SQL connection on a shared development host. The run held the shared build reservation and collected no independent host-calibration data. HTTP p95, throughput and cold-read costs require separate runs. [Individual samples and buffer counters](paired.json.gz)

## Correctness near the raster edge

The original framed query tried to warp a 0 × 0 raster for a strip outside the coverage, producing SQLSTATE `XX000` at seven sampled offsets between 1.001 and 2 source cells beyond the east edge. The server fix filters empty warp inputs and uses the existing NoData canvas logic when the single-raster query returns zero rows. It selects the requested raster's band layout. Four integration cases at offsets 0.5, 1.001, 2 and 2.001 verify a 32 × 32 response with the requested affine grid and no valid pixels. A separate case verifies empty output for a zero-band source and for a missing ID. All 94 selected PostgreSQL raster integration tests passed on PostgreSQL 17 with PostGIS 3.5.2 and the PNG, JPEG and GTiff drivers. [Original boundary sweep](../raster-guarded-preclip-20261206/README.md) · [Server fix and tests](https://github.com/honua-io/honua-server/commit/5703941523ba8a326a1ed1b68f87faf655355110)

With the fix applied to the captured warp SQL, all 49 comparisons passed. Each arm returned the same encoded TIFF bytes, affine grid, band metadata and null-aware sample and mask hashes for 46 controls. The three wholly outside windows returned zero raw SQL rows and reached the condition that triggers the C# canvas. The controls include valid zero samples, absent and explicit NoData, a mixed block seam, skewed and multiband fallback grids and 32 decimal-grid windows. Native256 and hd512 also matched the captured HTTP TIFF hashes. The four timing products were checked independently before timing. [All 49 paired signatures](oracles.json.gz) · [Captured HTTP queries and hashes](../raster-cumulative-stages-20261206/README.md)

## Reproduction

Use the dedicated checksummed GeoBench raster from the captured campaign. Its SHA-256 is `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. The replay verifies the source registration and 435 native blocks. Both arms start with the captured query and the empty-frame predicate from the linked server fix. The candidate materializes the search halo and clips each eligible block before union. Blocks qualify individually when they are axis-aligned, north-up and have one integer band with a declared NoData value matching the header. The original post-union clip, frame and TIFF encoder run in both arms. [Guard and fixture definitions](../../../scripts/honua-performance/follow-up/raster-window/guarded_preclip.py)

Run in the shared benchmark reservation from the repository root, with the dedicated PostGIS container running. The timing transaction forces custom plans, interleaves the four shapes, and alternates arm order within each shape. It runs two warm-up pairs followed by 12 measured pairs and records execution time, planning time and buffer counters. The published timing run used PostgreSQL 17.11, PostGIS 3.5.7 and GDAL 3.13.3 with JIT enabled. [Replay script](../../../scripts/honua-performance/follow-up/raster-window/guarded_native_pairs.py)

```sh
python3 scripts/honua-performance/follow-up/raster-window/guarded_native_pairs.py \
  --db gb-wcs-export-dec06-postgis-honua-1 \
  --output-dir results/guarded-native-window
```
