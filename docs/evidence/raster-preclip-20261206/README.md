# Clipping native raster blocks before mosaic

**Reject unconditional preclipping.** On Honua `e13ab22`, clipping selected blocks to a two-cell halo before union reduced the native256 median from 69.57 to 46.85 ms and produced the same public TIFF. All twelve north-up nearest-neighbor cases had identical TIFF bytes, output metadata and sample signatures across all three arms. On the skewed source, only the current and halo-once arms returned the 4,500-byte result on all three kernels. The preclip arm exceeded its statement budget on each. The evidence supports an HTTP trial restricted to north-up, native-level, nearest-neighbor requests with the current path retained for other grids, levels and resamplers.

| Source window → output | Current median ms | Halo once median ms | Preclip median ms | Paired preclip − current ms | Preclip faster than current | Paired preclip − halo once ms |
|---|---:|---:|---:|---:|---:|---:|
| Native 256² → 256² | 69.57 | 69.73 | 46.85 | −23.12 | 12/12 | −22.76 |
| Small 2² → 256² | 64.88 | 63.71 | 56.43 | −9.15 | 12/12 | −7.46 |
| Large 600² → 256² | 169.55 | 170.30 | 162.07 | −6.45 | 10/12 | −4.94 |
| HD 100² → 512² | 99.51 | 100.56 | 84.35 | −15.13 | 12/12 | −16.75 |

Across the 144 timed executions PostgreSQL reported zero shared-buffer reads, zero temporary blocks and no JIT compilation with JIT enabled. Materializing the halo alone preserved the output on every case. Relative to that control, preclip was faster on all twelve native, small and HD pairs and nine of twelve large pairs. The completed SQL session took 27.1 seconds. The timings describe a warm single-client database session. The public server was used previously to capture the reference query and TIFFs.

## Query and controls

The current Honua SQL selects native blocks using the request envelope expanded by two native cells. It unions every selected block, restores the original band NoData metadata and clips the mosaic to the request plus a one-cell margin before the output transform. The source is the same 7200×3600 EPSG:4326 UInt16 raster used by the cumulative HTTP comparison, with 435 native blocks. The public WCS and ImageServer native256 requests use the same statement and bind values. Hd512 uses the same statement with a different window and output size. [Captured SQL, binds and HTTP SHA-256 values](../raster-cumulative-stages-20261206/public-sql.json.gz).

Three arms project the complete TIFF and eight metadata fields. The **current** arm executes the captured cumulative SQL. **Halo once** materializes the two-cell selection envelope before the block join. **Preclip** uses that same envelope for the existing indexed selection and applies `ST_Clip(b.rast, halo, TRUE)` to every retained block inside `ST_Union`. All arms keep the original post-union clip and output transform. The two-cell envelope uses the larger scale-plus-skew magnitude from the two source axes, as in the current native-level selector.

The four timed windows cover a native 256×256 crop, a 2×2 and a 600×600 source window rendered at 256×256, and a 100×100 window rendered at 512×512. One warm-up per arm precedes twelve interleaved repetitions per window across all six arm orders twice. All timings use the execution time from `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)` in one retained PostgreSQL session with forced custom plans. The executor evaluates the row, including TIFF encoding and all projected metadata. These times exclude SQL planning, HTTP processing and client transfer. There is one client and one native source level.

For each equivalence check, the separate oracle materializes the actual TIFF, decodes it in PostGIS and compares its SHA-256, byte length, dimensions, CRS and bounds. Each band's receipt also includes its type, NoData, valid and valid-zero counts, sample sum and SHA-256 of the NULL-aware sample array. We also hash the raster's samples and per-band masks before TIFF serialization. This preserves evidence for mixed-band NoData handling even when the GeoTIFF driver can represent only one dataset-wide NoData value.

The additional windows cover a real tile corner, fractional coordinates, two padded world edges and a projected output. Two transaction-local 16×12 two-band sources add valid zeros, a NoData hole and four-pixel block seams on north-up and skewed grids. The skewed replay exercises nearest, bilinear and cubic resampling. This probe covers the native-block SQL path on the captured server revision. Inputs using other overview levels or selection rules require their own equivalence checks.

On the first pass, PostgreSQL canceled the preclip nearest-neighbor skewed oracle after 20 seconds at 16:46:28.186 UTC. Its log identifies `sig_synthetic_nearestneighbor_preclip` using raster 92, EPSG:4326 and a 32×32 output. The error context was `st_clip(raster,integer[],geometry,double precision[],boolean,boolean) line 8 at RETURN`. The completed replay gives each skewed preclip oracle three seconds and records SQLSTATE on cancellation. The other arms retain the original 20-second budget.

## Reproduction

From the GeoBench root with the dedicated cumulative fixture still provisioned, pass the native PostGIS container name. The script consumes the archived public SQL and confirms both native256 and hd512 against their captured HTTP SHA-256 values. Fixture tables and query settings are local to one rolled-back transaction.

```bash
with-build-lock python3 scripts/honua-performance/follow-up/raster-window/preclip-blocks.py \
  --db "$RASTER_DB_CONTAINER" --output results/raster-preclip
```

[All signatures and paired timing summaries](summary.json). [Physical plans, arm SQL and bound window parameters](plans.json.gz).
