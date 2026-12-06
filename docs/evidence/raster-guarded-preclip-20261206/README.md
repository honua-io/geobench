# Guarded native-block clipping for a nearest-neighbour raster export

**Decision. Hold the guarded preclip.** Of 49 paired SQL cases, 46 produced byte-identical TIFFs and one distant outside request returned zero rows in both arms. Two wholly outside requests inside or touching the halo raised the same PostgreSQL `XX000` in both arms. The named controls require either a valid raster or a documented empty result. Matching exceptions fail that gate. No guarded server build was published or timed, so this experiment establishes no HTTP p95, request rate or database cost for the proposed change. The earlier unguarded SQL timing applies to a different query. [Paired results](oracles.json.gz)

| Case | Cumulative and guarded results |
| --- | --- |
| Native256 | 131,546-byte TIFF, 65,536 valid pixels, hash matches the public response |
| Hd512 | 525,050-byte TIFF, 262,144 valid pixels, hash matches the public response |
| Unset NoData | Fallback, all 1,369 output pixels valid, including 209 zero samples |
| Explicit NoData of −32768 | 1,357 valid pixels, including 197 zero samples |
| Explicit NoData of 0 | 1,160 valid pixels, zero valid zero samples |
| Entirely NoData | Returned a 37 × 37 raster with zero valid pixels |
| Skewed or multiband with stale singleton metadata | Every source block used the fallback |
| Mixed qualification across a block seam | Six eligible blocks and three fallback blocks produced the same output |
| Edge-touching east, south and corner | Each returned a 32 × 32 all-NoData TIFF |
| Partial overlap and tile seam | 304 and 1,024 valid pixels in the respective 32 × 32 outputs |
| Decimal grids | Every affine grid, sample/mask hash and TIFF hash matched in 32 comparisons across two non-square resolutions |

On the synthetic two-band fallback, the TIFF decoder reported the first band’s −32768 NoData value for the second band, which had unset NoData before encoding. Both arms did this, and every null-aware sample hash survived TIFF decoding. The full receipt keeps the original and decoded metadata for each band.

## Where the outside request fails

Both arms had identical raw responses and pre-warp raster headers at all 19 sampled offsets from the east edge. A positive offset places the entire request outside the coverage. This diagnostic uses one square-cell grid. [Boundary sweep](boundary.json.gz)

| East offset of request start, in native cells | Sampled offsets | Eligible blocks in halo | Blocks with positive-area overlap | Raw result for both arms |
| --- | ---: | ---: | ---: | --- |
| −1, −0.5, −0.001 | 3 | 2 | 1 | Complete 32 × 32 TIFF |
| 0, 0.001, 0.49, 0.5, 0.51, 0.999, 1 | 7 | 2 | 0 | Complete 32 × 32 TIFF |
| 1.001, 1.25, 1.499, 1.5, 1.501, 1.999, 2 | 7 | 2 | 0 | PostgreSQL `XX000` |
| 2.001, 3 | 2 | 0 | 0 | Zero rows |

At each failing offset the common one-cell clip produced a non-null, 0 × 0 raster with zero bands and SRID 0. PostgreSQL then raised `RASTER_GDALWarp: Input raster has unknown (0) SRID` in the original export SELECT, before the verifier decoded anything. The cumulative SQL reproduces the failure itself. Requiring positive-area overlap would exclude the failing cases from a future optimization, but the existing fallback would still raise the same error. A production change would need an agreed empty-window response and coverage for this transition before the requested outside controls could qualify.

## Method

The probe compares the complete SQL row from cumulative Honua `e13ab22dfe821bf6a01a80961cd8fbd249e09e7e` with a guarded variant. Both start from the SQL and bind values recorded for a public TIFF export. The candidate materializes the existing two-native-cell halo and applies `ST_Clip` to each eligible block before `ST_Union`. The existing one-cell post-union clip, exact requested output grid, nearest-neighbour transform, canvas and TIFF encoder are common to both arms. The proposed HTTP scope was a same-CRS framed TIFF export with explicit nearest-neighbour interpolation at native resolution. Only the SQL transformation was exercised. The recorder verified that the WCS and ImageServer native256 requests used identical SQL, bind values and HTTP body hashes. Hd512 used the ImageServer capture.

A block qualifies when its X scale is positive and its Y scale is negative, both skews are zero, its real header has exactly one integer band and its sole declared NoData value equals the header value. This admits both zero and nonzero NoData. Blocks with missing NoData and multiband blocks use the original union input. Testing the actual band count also covers stale singleton NoData arrays on multiband blocks.

The public native256 and hd512 cases reuse the previous [captured request SQL and HTTP hashes](../raster-cumulative-stages-20261206/README.md). Nine transaction-local grids exercise signed integer values, legitimate zero samples, unset/zero/nonzero NoData, all-NoData tiles, skew, mixed eligible and fallback blocks, non-square cells, clipped boundaries and fractional source windows. For every returned raster, both arms serialize a complete TIFF. The comparison checks its SHA-256 and byte count, output extent and affine transform, declared band NoData, and null-aware sample/mask hashes before and after TIFF decoding. The normal importer derives level-one blocks by tiling the parent raster. Manually altered block geometry is outside these controls. Both arms ran against the dedicated PostGIS database on the sustained benchmark host, in its exclusive timing reservation. The transaction rolls back after collecting all responses. Each statement has a five-second timeout. A matching pair of SQL errors fails qualification.

Run from the repository root against the retained dedicated PostGIS fixture described in the linked capture. Use the shared heavy-work reservation if the machine also runs the timing campaign.

```sh
python3 scripts/honua-performance/follow-up/raster-window/guarded_preclip.py \
  --db gb-wcs-export-dec06-postgis-honua-1 \
  --output results/guarded-preclip/oracles.json
```

The qualification command writes every pair before returning exit status 1 when any required product fails. To reproduce the independent boundary diagnostic, run the following command against the same fixture.

```sh
python3 scripts/honua-performance/follow-up/raster-window/guarded_boundary.py \
  --db gb-wcs-export-dec06-postgis-honua-1 \
  --output results/guarded-preclip/boundary.json
```

The diagnostic executes the captured export through its original final `SELECT`, records the returned TIFF hash or database error, and separately inspects the raster entering the common frame warp. It measures the source grid at the east edge in one-cell units. In this synthetic grid a two-cell-wide request, spanning eight cells vertically, produces a 32 × 32 output. The receipt also records counts of eligible blocks intersecting the two-cell search halo and blocks with positive-area overlap against the actual request.

Repository validation passed Ruff, recursive Python compilation, 252 Python tests, JavaScript syntax checks and ShellCheck.
