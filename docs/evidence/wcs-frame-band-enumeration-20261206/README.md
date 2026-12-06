# Enumerating output bands in the raster frame canvas

This SQL experiment starts from the WCS window export at Honua `4d0cb9373562d098973dab3d9512f7f77c4d9230`. It measures a separate change in the framing step that fills cells outside the transformed window. The current query generates each band number and invokes PostGIS `ST_BandMetadata` for each. The candidate supplies an empty integer array to the function to enumerate all bands at once. It orders by the returned band number and filters the null-band sentinel. Both queries construct the same per-band canvas and restore the source's NoData metadata after merging and clipping.

Reproduce the study on the native raster fixture used for the [WCS window comparison](../wcs-raster-window-20261206/README.md). The inputs contain the actual parameterized SQL emitted by both Honua binaries and the parameters for all six request windows. Use the dedicated database containing the imported coverage.

```bash
suite=scripts/honua-performance/follow-up/raster-window
inputs=docs/evidence/wcs-raster-window-20261206/query-inputs.json.gz
out=results/wcs-canvas-study
mkdir -p "$out"
python3 "$suite/canvas_bands.py" --capture "$inputs" --db "$db" --output "$out/canvas.json"
python3 "$suite/summarize_canvas.py" --input "$out/canvas.json" --output "$out/summary.json"
```

For each shape and connection mode, both statements execute for one warmup pair and three measured pairs. Arm order reverses each round. The fresh-backend mode prepares each statement on a new connection. The pooled mode reuses one warmed connection per shape and forces custom plans throughout. PostgreSQL retains its default JIT setting. EXPLAIN ANALYZE reports planning and execution separately, with BUFFERS enabled and per-node timers disabled. In a separate execution for each arm and shape, the script compares the encoded output digest and eight grid metadata fields. It records that result alongside the timing observations for that arm and shape.

The correctness check also runs each captured canvas and its enclosing frame projection on synthetic multiband data. It compares padded output WKB, per-band NoData, pixel types, first-cell values in the empty canvas and SQL results for absent or malformed data. The malformed inputs additionally exercise the shared PostGIS WKB parser before either canvas can consume them. [Exact test fixtures](../../../scripts/honua-performance/follow-up/raster-window/canvas-semantics.sql)

At `4d0cb93`, `RasterGridFrameSql.BuildCanvasFramedRasterSql` supplies the padding branch of `FrameAlignedRaster`. The WCS window export calls this helper in `PostgresRasterStore`. The map compositor and the numeric and color image-tile expressions call it too. Direct SQL replay here covers the single-coverage export. Exact extent and alignment return the input raster without building the canvas. The independent `FrameAlignedRasterV1` expression is embedded in migration 008 and verified against the installed PostgreSQL function body. The candidate SQL is confined to the runtime helper.

## Source catalog reads on ImageServer

ImageServer export also performs a raster catalog query. At `4d0cb93`, `ImageServerExportHandler` calls `PostgresRasterStore.QueryRastersAsync`, whose projection reads the first band's NoData and checks every source band for uniformity. The primary WCS metadata lookup has its own copy of that expression. Those queries read the original raster, while this experiment enumerates bands on the cropped output raster during framing. An ImageServer comparison needs separate measurements for the catalog lookup and export statement to attribute a change in source TOAST accesses. [Primary WCS metadata measurements](../wcs-raster-window-20261206/README.md#primary-coverage-metadata)

## Direct SQL results

Times are the median PostgreSQL execution time in milliseconds from the three measured repetitions in each connection mode. The percent columns are the median within-pair changes.

| Window | Fresh per-band | Fresh all-band | Change | Pooled per-band | Pooled all-band | Change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| small | 161.1 | 91.5 | -43.2% | 126.7 | 82.2 | -35.8% |
| medium | 125.7 | 52.2 | -59.4% | 91.2 | 46.4 | -48.4% |
| large | 309.8 | 227.6 | -26.5% | 256.5 | 210.1 | -20.6% |
| aligned | 163.6 | 86.8 | -43.5% | 120.0 | 79.1 | -34.7% |
| padded | 134.5 | 34.1 | -74.7% | 82.1 | 27.2 | -68.1% |
| projected | 175.5 | 86.7 | -50.2% | 110.7 | 61.2 | -43.0% |

The two SQL statements returned identical raster digests and grid metadata on all six windows. The replay recorded 72 timed and 24 warmup EXPLAIN ANALYZE observations. The 13 synthetic cases passed in both arms. Across these six windows, the estimated canvas sort cardinality fell from 1,000,000 rows to 995 for one actual band. The estimated query cost fell from 177,222.88 to 425.81, and PostgreSQL compiled 67 and zero JIT functions respectively. The comparison changes both the function invocation and the resulting plan. It measures their combined effect with the host’s default JIT configuration. The direct timing covers a single-band source. The multiband and malformed fixtures check correctness.

[Raw SQL observations, semantic results and 12 representative plans](sql-replay.json.gz) · [Per-shape repetitions, medians and ranges](summary.json)

## Replaying the managed server comparison

Build the two Honua revisions with the managed Release instructions in the fixture setup. Tag the two local images with the `geobench/honua-wcs-window` repository and their full source revision, as shown below. The candidate changes the runtime canvas projection. Set the project, KMS, source and per-run state variables from the fixture setup before running the following commands from GeoBench's root. [Fixture and build setup](../../../scripts/honua-performance/follow-up/raster-window/README.md)

```bash
export RASTER_BASE_IMAGE=geobench/honua-wcs-window:4d0cb9373562d098973dab3d9512f7f77c4d9230
export RASTER_CANDIDATE_IMAGE=geobench/honua-wcs-window:9d2c3cc689e45a5ec57d3e99341d86c2a9861e18
suite=scripts/honua-performance/follow-up/raster-window
base="http://localhost:${HONUA_PORT:-38681}"
candidate="http://localhost:${RASTER_CANDIDATE_PORT:-38683}"
db="$COMPOSE_PROJECT_NAME-postgis-honua-1"
bash "$suite/stack.sh" up
bash "$suite/stack.sh" candidate
python3 "$suite/experiment.py" capture --base "$base" --db "$db" --output "$RASTER_STATE/base"
python3 "$suite/verify_primary.py" --source "$GEOBENCH_RASTER_PATH" --baseline "$base" \
  --candidate "$candidate" --output "$RASTER_STATE/oracle.json"
python3 "$suite/resources.py" --baseline "$COMPOSE_PROJECT_NAME-honua-1" \
  --candidate "$COMPOSE_PROJECT_NAME-candidate" --db "$db" --output "$RASTER_STATE/resources.json"
python3 "$suite/replay_http.py" --baseline "$base" --candidate "$candidate" --db "$db" \
  --capture "$RASTER_STATE/base" --output "$RASTER_STATE/paired" --clients 2 --cycles 8 --pairs 3
python3 "$suite/primary_evidence.py" --state "$RASTER_STATE" --output "$RASTER_STATE/archive"
bash "$suite/stack.sh" down
```
