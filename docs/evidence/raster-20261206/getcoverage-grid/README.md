# WCS GetCoverage primary grid lookup

On the single-band PostGIS fixture, Honua revision `9de7bd1a24873eeebe93ccb8c6f1ba1a4fb9ddaa` reads the primary raster's band NoData before every WCS GetCoverage export. PostgreSQL fetches the large raster value from its TOAST storage for that lookup. The renderer already obtains each requested band's NoData from the raster it exports. Revision `346dbd05c86dd2aa2ac4497b37f5608808af21d8` lets WCS GetCoverage ask PostGIS for the primary raster's grid without reading its band NoData. The change applies to both WCS 1.0 and 2.0.1.

Both the full and grid readers select the same primary row in acquisition-date, creation-date and ID order and use the same affine transform, envelope, projection, dimensions and band metadata. The grid reader returns the existing unavailable-NoData representation. DescribeCoverage still calls the full reader so it can publish the source's NoData values. Stores implementing only the original raster interface still receive the full lookup. Zarr slice selection and rendering use their existing paths.

## Measured result

Retain the grid lookup for WCS GetCoverage. All three pairs reduced overall p95 and increased verified throughput. Both images returned the expected TIFF for all 240 measured requests per arm. The source oracle and both versions' full DescribeCoverage responses matched across images, including NoData 0. The padded control correctly masked 32,768 of its 65,536 cells.

Each value below is the median across three blocks, followed by its range. The final column summarizes the three within-pair changes.

| Metric | Full metadata | Grid metadata | Within-pair change |
| --- | ---: | ---: | ---: |
| Overall p95, ms | 326.4 (308.3–332.6) | 293.5 (279.1–301.6) | -10.1% (-16.1% to -2.2%) |
| Verified responses/s | 10.31 (9.92–10.75) | 12.98 (12.70–13.29) | +25.8% (+18.1% to +33.9%) |
| Small p95, ms | 252.7 (249.7–266.1) | 189.9 (182.2–198.3) | -27.0% (-28.6% to -21.5%) |
| Medium p95, ms | 179.4 (152.5–206.5) | 140.7 (128.1–159.5) | -28.6% (-31.8% to +4.6%) |
| Large p95, ms | 345.1 (342.2–438.6) | 370.5 (353.5–411.8) | +2.4% (-15.5% to +20.4%) |
| Aligned p95, ms | 278.0 (249.2–418.0) | 185.3 (172.8–203.6) | -33.3% (-58.7% to -18.3%) |
| Padded p95, ms | 195.8 (157.0–332.6) | 98.5 (96.1–121.3) | -38.0% (-71.1% to -37.3%) |
| Primary metadata SQL, ms/request | 36.75 (34.48–37.37) | 0.35 (0.34–0.36) | -99.1% (-99.1% to -98.9%) |
| Primary metadata SQL, shared buffer accesses/request | 6,602.9 (6,600.0–6,603.3) | 32.0 (32.0–32.0) | -99.5% (-99.5% to -99.5%) |
| Export SQL, ms/request | 141.80 (135.34–144.24) | 140.39 (135.87–142.62) | -1.0% (-5.8% to +5.4%) |
| Export SQL, shared buffer accesses/request | 51.5 (45.8–51.6) | 45.8 (45.8–45.8) | -11.0% (-11.3% to +0.0%) |
| `raster_data` TOAST accesses/request | 6,672.6 (6,510.0–7,079.6) | 16.5 (15.8–16.9) | -99.8% (-99.8% to -99.8%) |
| `raster_blocks` TOAST accesses/request | 5.2 (5.2–5.6) | 5.3 (5.2–5.5) | -0.7% (-0.9% to +1.4%) |

The primary metadata statement and the export statement each ran exactly once per measured request. Neither statement touched temporary blocks. The grid lookup removed almost all source raster TOAST activity. Export SQL time varied from −5.8% to +5.4% between pairs. Relation-level TOAST counts include every buffered visit during the observation interval and can reflect delayed statistics updates. The large window’s p95 varied in both directions, and its median paired change was +2.4%. The results describe these windows on one single-band source at two clients. [Per-request measurements and SQL counters](http-blocks.json.gz) · [Recomputed summary](summary.json)

## Trial design

Three alternating pairs compare managed Release images on one dedicated, read-only fixture. Both servers have four CPUs, 4 GiB, fixed database admission of six and disabled exact response caching. The same PostGIS database stores the 7200 × 3600 single-band source and its native blocks. Each 80-request block uses two closed-loop clients, ten excluded warmup requests and sixteen timed requests for each of five WCS 1.0 windows. All five invoke the changed GetCoverage lookup. Nearest-rank p95 for sixteen samples is the slowest sample. Throughput counts source-verified responses over the measured wall-clock interval. The projected request and the WCS 2 aligned request are preflight controls. [Resource limits and image digests](resources.json)

The independent oracle compares each output's CRS, dimensions, affine transform, band count, data type, NoData and all 65,536 sample values and validity bits against the source GeoTIFF. Six WCS 1.0 windows include partial out-of-bounds coverage and reprojection. One aligned native-grid WCS 2.0.1 request exercises the second protocol implementation. The two complete DescribeCoverage XML bodies for each version are checked across revisions, including grid dimensions and NoData. Every timed request also checks the exact preflight-verified TIFF digest. [Source and response checks](oracle.json)

The focused server tests passed on the candidate. Eleven PostgreSQL raster CRUD tests include comparison of the full and grid projections on the primary row, along with empty and missing-table cases. Seventy-seven WCS protocol tests cover GetCoverage grid selection and DescribeCoverage NoData handling. Eight WCS 2 Zarr endpoint integration tests also passed, including the existing provider that implements only the original raster interface.

## Reproduction

Use the [image and fixture instructions](../../../../scripts/honua-performance/follow-up/raster-window/README.md) with the revisions above and point the two application URLs at the same dedicated database. The oracle requires Rasterio and NumPy. Start with independently checked baseline captures for the five timed WCS 1.0 shapes, generated by the fixture instructions. Use a fresh results directory.

```bash
suite=scripts/honua-performance/follow-up/raster-window
state="$RASTER_STATE/getcoverage-grid"
mkdir -p "$state"
python3 "$suite/resources.py" --baseline "$BASELINE_CONTAINER" --candidate "$CANDIDATE_CONTAINER" \
  --db "$DB_CONTAINER" --output "$state/resources.json"
python3 "$suite/verify_primary.py" --wcs2-grid --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --source "$GEOBENCH_RASTER_PATH" --output "$state/oracle.json"
python3 "$suite/replay_http.py" --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --db "$DB_CONTAINER" --capture "$RASTER_STATE/base" --output "$state/paired" --clients 2 --cycles 8 --pairs 3
python3 "$suite/primary_evidence.py" --state "$state" --output "$state/archive"
```

Recalculate the checked-in summary offline with `python3 scripts/honua-performance/follow-up/raster-window/primary_evidence.py --output docs/evidence/raster-20261206/getcoverage-grid`.
