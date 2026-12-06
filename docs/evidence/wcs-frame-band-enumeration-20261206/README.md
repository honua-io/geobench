# Enumerating output bands in the raster frame canvas

This SQL experiment starts from the WCS window export at Honua `4d0cb9373562d098973dab3d9512f7f77c4d9230`. It measures a separate change in the framing step that fills cells outside the transformed window. The current query generates each band number and invokes PostGIS `ST_BandMetadata` for each. The candidate supplies an empty integer array to the function to enumerate all bands at once. It orders by the returned band number and filters the null-band sentinel. Both queries construct the same per-band canvas and restore the source's NoData metadata after merging and clipping.

Reproduce the study on the native raster fixture used for the [WCS window comparison](../wcs-raster-window-20261206/README.md). The input archive contains the SQL emitted by the earlier window comparison. This study starts with its `4d0cb93` export statement and six bound parameter sets, then changes the canvas expression. Use the dedicated database containing the imported coverage.

```bash
suite=scripts/honua-performance/follow-up/raster-window
inputs=docs/evidence/wcs-raster-window-20261206/query-inputs.json.gz
out=results/wcs-canvas-study
mkdir -p "$out"
python3 "$suite/canvas_bands.py" --capture "$inputs" --db "$db" --output "$out/canvas.json"
python3 "$suite/summarize_canvas.py" --input "$out/canvas.json" --output "$out/summary.json"
```

For each shape and connection mode, both statements execute for one warmup pair and three measured pairs. Arm order reverses each round. The fresh-backend mode prepares each statement on a new connection. The pooled mode reuses one warmed connection per shape and forces custom plans throughout. PostgreSQL retains its default JIT setting. EXPLAIN ANALYZE reports planning and execution separately, with BUFFERS enabled and per-node timers disabled. In a separate execution for each arm and shape, the script compares the encoded output digest and eight grid metadata fields. It records that result alongside the timing observations for that arm and shape.

The correctness check also runs each captured canvas and its enclosing frame projection on synthetic multiband data. It compares padded output WKB, per-band NoData, pixel types, first-cell values in the empty canvas and SQL results for absent or malformed data. Both projections returned PostgreSQL error code `XX000` for zero bands and zero dimensions, and the malformed inputs exercised the shared PostGIS WKB parser. Padding preserved missing NoData values in both positions of the tested two-band rasters and preserved NaN in mixed pixel types. [Exact test fixtures](../../../scripts/honua-performance/follow-up/raster-window/canvas-semantics.sql)

At `4d0cb93`, `RasterGridFrameSql.BuildCanvasFramedRasterSql` supplies the padding branch of `FrameAlignedRaster`. The WCS window export calls this helper in `PostgresRasterStore`. The map compositor and the numeric and color image-tile expressions call it too. Direct SQL replay here covers the single-coverage export. Exact extent and alignment return the input raster without building the canvas. The independent `FrameAlignedRasterV1` expression is embedded in migration 008 and verified against the installed PostgreSQL function body. The candidate SQL is confined to the runtime helper.

## Cropped multiband NoData restoration

After building the canvas, the runtime helper checks each band of the cropped raster with `ST_BandNoDataValue`. If a multiband raster has a band without a NoData value, the restoration step reads the per-band values again. The multiband fixtures confirm output parity, while all six timed windows have one band. The cost of restoring multiband NoData remains unmeasured. A representative multiband window with mixed NoData values would isolate this step from reads of the original coverage.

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

## Session-local JIT control

A second execution repeated the six windows in both connection modes with PostgreSQL JIT disabled for the study connections. Both arms compiled zero functions. All 96 SQL hashes and attached output checks matched the default-JIT run by shape, connection, arm and round. The 13 semantic fixtures returned identical results across runs. Times are median execution milliseconds across three measured repetitions. Percentages show the median and range of within-pair changes. [Raw observations and plans](jit-off.json.gz)

| Window | Fresh per-band | Fresh all-band | Paired change | Pooled per-band | Pooled all-band | Paired change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| small | 86.2 | 89.0 | -2.2% (-2.4 to +7.8%) | 78.4 | 78.8 | +3.3% (+0.3 to +4.4%) |
| medium | 51.8 | 49.8 | -2.1% (-6.4 to +1.2%) | 44.6 | 43.4 | -2.7% (-7.1 to -2.6%) |
| large | 210.9 | 212.0 | -3.1% (-3.9 to +24.2%) | 251.4 | 242.2 | -3.7% (-5.7 to -1.5%) |
| aligned | 86.2 | 89.4 | -4.2% (-6.3 to +6.9%) | 76.3 | 78.5 | +3.0% (-5.2 to +10.4%) |
| padded | 31.9 | 33.9 | +22.4% (-5.8 to +163.6%) | 22.9 | 22.6 | -1.4% (-6.8 to -0.7%) |
| projected | 72.6 | 71.9 | -0.9% (-10.8 to +1.4%) | 52.5 | 49.7 | -5.4% (-16.0 to -4.1%) |

At default settings the large consistent gains coincided with the original query crossing the planner's JIT cost threshold. Disabling JIT removed most of the difference on this one-band fixture. Eleven of the twelve paired median changes were within 5.4% of zero. The fresh padded runs varied widely. The HTTP comparison used the original PostgreSQL configuration throughout.

```bash
python3 "$suite/canvas_bands.py" --capture "$inputs" --db "$db" --jit-off --output "$out/jit-off.json"
python3 "$suite/summarize_canvas.py" --input "$out/jit-off.json" --output "$out/jit-summary.json"
```

## Managed HTTP results

Honua `4d0cb93` and `9d2c3cc` each served three blocks with two concurrent persistent clients against the same dedicated PostGIS fixture. Arm order reversed in the middle pair. Each block contained ten warmups and 80 measured requests rotating five 256 × 256 WCS 1.0 GetCoverage windows. Each application and the database had four CPUs and 4 GiB of memory. Both builds used fixed six-connection admission and disabled exact response caching. The five workload shapes used the runtime padding expression in the captured plans. [Image, assembly and resource receipts](http/resources.json)

All 480 timed responses returned HTTP 200, the GeoTIFF content type and the expected payload hash. Independent checks matched every decoded pixel and mask to the source across all six windows, including the projected control. Both revisions also returned the same WCS 1.0.0 and 2.0.1 coverage descriptions. [Source and response checks](http/oracle.json)

The live small-window SQL captured from the compiled candidate matched the transformed query text for all six direct-SQL shapes. All seven bound parameters matched the original small-window capture. The candidate passed 56 PostgreSQL integration tests covering export, overviews, grid tiles and map rendering, with zero failures and zero skips. [Compiled SQL receipt](compiled-sql.json) · [Focused server test results](server-tests.json)

Values are medians and ranges across three blocks per arm. Each percentage uses paired block changes. The all-window p95 uses the nearest rank of 80 requests. Each window contributes 16 responses per block, so its nearest-rank p95 is the maximum.

| Measure | Per-band | All-band | Paired change |
| --- | ---: | ---: | ---: |
| All windows, p95 ms | 401.7 (382.6 to 405.2) | 329.5 (328.7 to 355.8) | -13.9% (-18.9 to -11.4%) |
| Requests/s | 7.61 (7.37 to 7.78) | 9.78 (9.35 to 10.07) | +28.4% (+26.8 to +29.4%) |
| Small, p95 ms | 367.6 (286.7 to 650.6) | 249.8 (229.1 to 355.8) | -32.1% (-45.3 to -20.1%) |
| Medium, p95 ms | 296.1 (264.2 to 302.6) | 192.4 (186.2 to 213.5) | -29.5% (-36.4 to -27.9%) |
| Large, p95 ms | 470.4 (409.3 to 517.8) | 424.8 (390.1 to 482.2) | -17.1% (-18.0 to +17.8%) |
| Aligned, p95 ms | 280.7 (269.4 to 496.2) | 233.8 (210.9 to 253.6) | -24.9% (-48.9 to -13.2%) |
| Padded, p95 ms | 219.0 (209.0 to 254.0) | 148.3 (147.2 to 192.9) | -29.0% (-42.0 to -11.9%) |
| Export SQL, ms/request | 142.2 (138.9 to 145.3) | 94.9 (92.2 to 97.9) | -33.7% (-34.7 to -31.2%) |
| Primary metadata SQL, ms/request | 104.6 (103.1 to 106.6) | 102.9 (98.4 to 107.3) | -0.2% (-5.9 to +0.7%) |

Each measured request executed one metadata query and one export, with zero temporary block reads or writes on either statement. Median shared block accesses per request were 45.8 in the export and 19,730 in the metadata query in both arms. The candidate improved aggregate p95 and throughput in all three pairs. The large window's maximum increased by 17.8% in one pair and decreased in the other two. Retain the runtime band enumeration for a cumulative comparison. These HTTP timings cover one source band, two clients and the single-coverage WCS execution path. [Per-request latencies and SQL counters](http/http-blocks.json.gz) · [Unrounded summary](http/summary.json)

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
python3 "$suite/experiment.py" capture --base "$candidate" --db "$db" --shapes small \
  --output "$RASTER_STATE/candidate"
PYTHONPATH="$suite" python3 - "$RASTER_STATE" <<'PY'
import json
import sys
from pathlib import Path
from canvas_bands import candidate
root = Path(sys.argv[1])
original, compiled = (json.loads((root / arm / 'small.json').read_text()) for arm in ('base', 'candidate'))
assert candidate(original['query']) == compiled['query'] and original['parameters'] == compiled['parameters']
PY
python3 "$suite/verify_primary.py" --source "$GEOBENCH_RASTER_PATH" --baseline "$base" \
  --candidate "$candidate" --output "$RASTER_STATE/oracle.json"
python3 "$suite/resources.py" --baseline "$COMPOSE_PROJECT_NAME-honua-1" \
  --candidate "$COMPOSE_PROJECT_NAME-candidate" --db "$db" --output "$RASTER_STATE/resources.json"
python3 "$suite/replay_http.py" --baseline "$base" --candidate "$candidate" --db "$db" \
  --capture "$RASTER_STATE/base" --output "$RASTER_STATE/paired" --clients 2 --cycles 8 --pairs 3
python3 "$suite/primary_evidence.py" --state "$RASTER_STATE" --output "$RASTER_STATE/archive"
bash "$suite/stack.sh" down
```
