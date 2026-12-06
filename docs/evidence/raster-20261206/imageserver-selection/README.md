# ImageServer export selection on single-band rasters

Honua's ImageServer selects candidate rasters before rendering an export. On the 7200 × 3600 single-band fixture, the selection SQL reads band 1's NoData value, then reads it twice more to determine whether all bands share that value. PostgreSQL fetches the large stored raster for those operations. Revision `3c69460caee0e703fcb38aaf2b9eb7473a354e76` takes the actual raster's band count, returns true for the single-band case, and keeps the existing null-safe comparison for multiple bands. A shared projection covers the selection query, ID lookup, catalog, listing and full primary metadata reader. The baseline is its parent `346dbd05c86dd2aa2ac4497b37f5608808af21d8`.

## Results and decision

Retain the single-band selection change. Median mixed-export p95 fell from 285.7 to 222.1 ms. Across three pairs the reduction ranged from 21.1% to 25.9%, and throughput rose from 8.36 to 11.87 verified exports/s. All 432 timed exports, 36 warmups and both timed WCS controls returned the expected TIFFs. The table gives the median of the three p95 measurements per build. [Server revision](https://github.com/honua-io/honua-server/commit/3c69460caee0e703fcb38aaf2b9eb7473a354e76) · [Per-block measurements](http-blocks.json.gz)

| Export | Baseline p95 | Candidate p95 | Paired reduction range |
| --- | ---: | ---: | ---: |
| 100 × 100 to 256 × 256 | 230.1 ms | 149.8 ms | 32.1–37.3% |
| 100 × 100 to 512 × 512 | 297.3 ms | 226.1 ms | 22.3–25.0% |
| Native 256 × 256 | 266.2 ms | 197.4 ms | 19.7–33.2% |

Each measured export executed one selection statement and one render statement. Selection execution time fell from 98.7 to 34.4 ms per request, while render time was 122.3 and 120.7 ms. Selection shared-buffer hits fell from 19,740 to 6,606 per export. Across each complete export, the original raster’s TOAST relation saw 19,227 and 6,602 buffer accesses per request. Six paired query plans returned identical metadata and recorded zero shared-buffer reads. The optimized single-band path still reads the parent raster once for the authoritative NoData value. Timing covers one single-band source. [SQL comparison](selection.json) · [HTTP and database summary](summary.json)

## Workload and checks

Two closed-loop clients alternate three ImageServer exports. Each pair runs both images against the same dedicated PostGIS database and the same source file. Each arm warms up with six requests, then measures 24 complete responses per shape. The three pairs reverse image order on the middle repetition. Each output uses nearest-neighbor interpolation, one numeric TIFF band and an aligned EPSG:4326 window.

| Scenario | Source window | Delivered grid |
| --- | --- | --- |
| medium | 100 × 100 | 256 × 256 |
| hd512 | 100 × 100 | 512 × 512 |
| native256 | 256 × 256 | 256 × 256 |

The source oracle independently reconstructs the expected output grid, samples and validity mask. Each timed response must match its preflight TIFF byte for byte. PostgreSQL statement counters cover the timed requests. Relation TOAST counters include hits and reads, which can revisit the same cached block. Latency to complete HTTP headers is recorded separately from latency to read the complete body. A separate WCS control exercises an aligned GetCoverage on each build.

All 19 PostgreSQL raster CRUD and catalog integration tests passed on the candidate. One test adds a second band with a different NoData value while leaving the stored band count stale. The ID lookup, selection, catalog and listing each preserved the first band's NoData and changed their uniformity flag after adding the second band. [Integration test](https://github.com/honua-io/honua-server/blob/3c69460caee0e703fcb38aaf2b9eb7473a354e76/tests/dotnet/Honua.Db.Postgres.Tests/Features/Raster/PostgresRasterStoreCrudTests.cs#L62)

## Reproduction

Set up the [raster fixture and managed images](../../../../scripts/honua-performance/follow-up/raster-window/README.md) for the two revisions above. Set the application URLs and container names, the dedicated database container, and the source GeoTIFF path. Run the following commands from GeoBench in a Python environment with Rasterio and NumPy. Use a fresh output directory on each run.

```bash
suite=scripts/honua-performance/follow-up/raster-window
state="$RASTER_STATE/imageserver-selection"
mkdir -p "$state"
python3 "$suite/resources.py" --baseline "$BASELINE_CONTAINER" --candidate "$CANDIDATE_CONTAINER" \
  --db "$DB_CONTAINER" --output "$state/resources.json"
python3 "$suite/selection_probe.py" --base "$BASELINE_URL" --source "$GEOBENCH_RASTER_PATH" \
  --db "$DB_CONTAINER" --output "$state"
python3 "$suite/selection_http.py" --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --source "$GEOBENCH_RASTER_PATH" --db "$DB_CONTAINER" --output "$state/paired"
python3 "$suite/experiment.py" capture --base "$BASELINE_URL" --db "$DB_CONTAINER" \
  --shapes aligned --output "$state/wcs-capture"
python3 "$suite/replay_http.py" --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --db "$DB_CONTAINER" --capture "$state/wcs-capture" --shapes aligned --clients 1 --pairs 1 --cycles 1 \
  --output "$state/wcs-regression"
python3 "$suite/selection_evidence.py" --state "$state" --output "$state/archive"
```

Recalculate the [summary](summary.json) from checked-in evidence with `python3 scripts/honua-performance/follow-up/raster-window/selection_evidence.py --output docs/evidence/raster-20261206/imageserver-selection`.
