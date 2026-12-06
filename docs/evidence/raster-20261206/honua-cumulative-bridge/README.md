# Direct Honua comparison across seven raster products

This comparison links the Honua build used in the sustained GeoServer matrix (`9de7bd1`) with the cumulative Honua build (`e13ab22`) on the same imported GeoTIFF. The latter contains the WCS GetCoverage grid lookup, ImageServer raster selection without redundant band reads, and the export canvas query change. Each arm served the same seven explicit nearest-neighbor requests.

Both builds returned the independently verified product for all 2,016 measured requests and 420 warmups. The cumulative build reduced full-body p95 and increased verified throughput in all 42 adjacent pairs. Across the 14 product/concurrency combinations, median paired p95 fell 26.0–76.6% and throughput rose 51.9–259.9%. WCS showed its largest improvement for the 16-pixel source window at four clients and its smallest for the 384-pixel source window at one client. The six ImageServer combinations improved p95 by 44.7–59.8%.

## Elapsed latency and throughput

The p95 and verified responses per second columns show medians of three blocks, baseline → cumulative. The change columns summarize within-pair percentages as median (minimum to maximum). Each block has 24 measured requests. The successful response p95 uses nearest rank 23, including time from starting the request through consuming its last byte. Rate is verified responses divided by the interval from the first measured request start to the final measured response completion.

| Endpoint | Window | Clients | p95, ms | Paired p95 change | Responses/s | Paired rate change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| WCS | medium | 1 | 178.8 → 56.8 | -67.4% (-68.5 to -65.7) | 7.17 → 18.75 | +167.5% (+158.1 to +182.4) |
| WCS | medium | 4 | 212.2 → 75.5 | -62.7% (-68.3 to -59.8) | 21.93 → 57.46 | +167.3% (+63.7 to +204.1) |
| WCS | native256 | 1 | 170.9 → 82.1 | -49.8% (-52.0 to -48.4) | 6.32 → 12.88 | +103.7% (+100.2 to +106.2) |
| WCS | native256 | 4 | 259.1 → 108.4 | -58.1% (-60.2 to -30.2) | 18.23 → 42.03 | +134.1% (+77.9 to +136.8) |
| WCS | source16 | 1 | 136.4 → 45.5 | -68.1% (-68.4 to -65.6) | 8.18 → 23.42 | +196.4% (+186.4 to +211.3) |
| WCS | source16 | 4 | 212.0 → 49.7 | -76.6% (-80.4 to -66.6) | 24.06 → 86.58 | +259.9% (+203.6 to +357.1) |
| WCS | source384 | 1 | 202.5 → 146.6 | -26.0% (-34.6 to -25.7) | 5.25 → 8.10 | +51.9% (+41.9 to +62.5) |
| WCS | source384 | 4 | 281.3 → 149.4 | -46.9% (-47.2 to -41.9) | 15.93 → 28.72 | +81.1% (+72.7 to +84.5) |
| ImageServer | medium | 1 | 210.0 → 86.5 | -58.8% (-62.4 to -52.3) | 5.18 → 12.30 | +139.1% (+121.2 to +141.9) |
| ImageServer | medium | 4 | 261.8 → 115.0 | -59.2% (-65.2 to -55.7) | 16.35 → 39.51 | +157.6% (+139.8 to +158.4) |
| ImageServer | hd512 | 1 | 286.9 → 164.5 | -44.7% (-46.3 to -42.7) | 3.91 → 6.74 | +78.3% (+68.7 to +80.5) |
| ImageServer | hd512 | 4 | 413.5 → 224.3 | -45.8% (-51.6 to -25.6) | 11.46 → 20.88 | +82.3% (+48.6 to +122.2) |
| ImageServer | native256 | 1 | 236.6 → 125.7 | -48.4% (-50.4 to -46.7) | 4.45 → 8.61 | +93.6% (+83.3 to +101.3) |
| ImageServer | native256 | 4 | 369.0 → 143.5 | -59.8% (-63.3 to -59.8) | 12.39 → 29.69 | +139.7% (+113.7 to +156.5) |

## HTTP response and database stages

Each entry is the median of three blocks per arm. Header p95 ends when the client has parsed the response headers. Transfer p95 spans the remainder of the body read. Each interval has its own percentile. PostgreSQL means use statement execution milliseconds divided by measured attempts. Both arms executed one metadata lookup and one export statement for every measured request in all 84 blocks. WCS uses the primary raster lookup and ImageServer uses the intersecting-raster selection. TOAST accesses are cumulative buffer hits plus reads on the parent `raster_data` TOAST relation divided by attempts, across all SQL activity in the block. PostgreSQL flushes relation counters asynchronously, so individual block deltas can include activity from an adjacent block.

| Endpoint | Window | Clients | Header p95, ms | Transfer p95, ms | Lookup SQL, ms/req | Export SQL, ms/req | Parent TOAST/req |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| WCS | medium | 1 | 178.6 → 56.7 | 0.14 → 0.17 | 33.1 → 0.3 | 93.9 → 47.6 | 6,510.2 → 15.8 |
| WCS | medium | 4 | 212.1 → 75.4 | 0.11 → 0.21 | 39.9 → 0.4 | 119.2 → 53.2 | 7,324.0 → 7.4 |
| WCS | native256 | 1 | 170.7 → 82.0 | 0.14 → 0.13 | 31.4 → 0.3 | 114.1 → 72.0 | 6,510.0 → 15.3 |
| WCS | native256 | 4 | 259.0 → 108.4 | 0.20 → 0.28 | 39.7 → 0.3 | 157.4 → 87.8 | 7,052.8 → 16.7 |
| WCS | source16 | 1 | 136.3 → 45.4 | 0.15 → 0.13 | 32.1 → 0.3 | 79.3 → 36.7 | 5,967.8 → 13.1 |
| WCS | source16 | 4 | 211.9 → 49.7 | 0.20 → 0.25 | 39.2 → 0.4 | 101.1 → 39.3 | 5,969.2 → 10.8 |
| WCS | source384 | 1 | 202.4 → 145.9 | 0.15 → 0.14 | 31.3 → 0.3 | 146.6 → 117.5 | 6,510.0 → 16.0 |
| WCS | source384 | 4 | 281.2 → 149.3 | 0.20 → 0.15 | 39.6 → 0.4 | 191.1 → 128.8 | 5,696.8 → 18.5 |
| ImageServer | medium | 1 | 209.9 → 86.4 | 0.14 → 0.15 | 94.8 → 31.8 | 86.4 → 44.0 | 19,498.0 → 6,511.8 |
| ImageServer | medium | 4 | 261.7 → 114.9 | 0.14 → 0.12 | 112.4 → 37.2 | 114.1 → 56.3 | 19,498.0 → 4,612.9 |
| ImageServer | hd512 | 1 | 286.6 → 164.2 | 0.59 → 1.17 | 96.5 → 32.4 | 147.2 → 105.4 | 19,498.0 → 6,512.0 |
| ImageServer | hd512 | 4 | 412.9 → 222.3 | 2.30 → 1.41 | 121.1 → 41.1 | 200.1 → 136.3 | 19,497.5 → 6,239.4 |
| ImageServer | native256 | 1 | 236.5 → 125.6 | 0.14 → 0.14 | 95.1 → 31.8 | 120.0 → 78.6 | 19,498.0 → 6,512.0 |
| ImageServer | native256 | 4 | 368.7 → 143.5 | 0.35 → 0.19 | 128.7 → 37.5 | 167.8 → 89.9 | 18,686.8 → 7,055.2 |

WCS lookup time fell to 0.3–0.4 ms per request. Export accounted for 36.7–128.8 ms per request on those same windows. ImageServer selection still averaged 31.8–41.1 ms per request and all three single-client ImageServer windows retained about 6,512 parent TOAST accesses per request. The largest ImageServer response, `hd512`, spent 105.4–136.3 ms in export SQL on the cumulative build. These remaining costs are visible even with warm database buffers.

## Source and trial design

Rasterio independently decoded the source GeoTIFF and calculated the nearest-neighbor values, validity mask and target grid for each timed request. Both builds passed source, decoded sample, mask, band type, NoData, affine grid and CRS checks. The source is a 7,200 × 3,600, single-band UInt16 EPSG:4326 raster with NoData 0. The default fixture has valid pixels throughout these windows. After each block the client verified every transferred TIFF against its audited encoded digest, with a decoded-product check for alternate encodings. [Requests, source reference and product digests](oracles.json)

Trials ran under the global performance lease. Each app and the shared read-only PostGIS database had four CPUs and 4 GiB. Both apps disabled response caching and adaptive admission, fixed database admission at six, and used a connection pool with minimum three and maximum six. Container identity, lifecycle and resource limits matched the recorded preflight and completion receipts. PostgreSQL statement counters and relation I/O were sampled after warmup and after completing each timed block. The snapshots sit outside the timed interval. All 160 focused server tests passed against the cumulative revision. [Images, lifecycle and configuration](summary.json) · [Managed build, assembly digests and tests](cumulative-build.json)

Each cell paired adjacent baseline and candidate blocks three times, reversed arm order between repetitions, and ran one and four persistent HTTP clients separately. First-arm assignments were 21 baseline and 21 cumulative across the 42 pairs. Each client issued two warmup requests before measurement. Cells are fixed-count local bursts with warm services and a shared OS/database cache. The runs describe this source, these seven products and the specified concurrency. Three repetitions expose directional variability but provide limited tail coverage. [Raw attempts](attempts.csv.gz) · [Block timings and query IDs](blocks.json.gz)

Run `python3 docs/evidence/raster-20261206/honua-cumulative-bridge/verify.py` from the repository root to check the archive offline. It recomputes nearest-rank percentiles, elapsed throughput, SQL means, TOAST access counts and pair ratios from the recorded block counters and HTTP attempts, and verifies every response digest against the source-checked product. [Offline verifier](verify.py)

## Reproduction

Build both pinned Honua revisions with the matched managed Release settings, provision the native PostGIS source, and launch each app on the same dedicated database. Install Rasterio and NumPy in the Python caller, and run the driver under an exclusive benchmark reservation. The source file digest must equal `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. The archive uses harness revision `8d1d85fe3dc61d02cc239eed978063887ce39ba6`. [Fixture and image build](../../../../scripts/honua-performance/follow-up/raster-window/README.md) · [Replay and pin verification](../../../../scripts/replay-honua-raster-bridge.py)

```bash
python3 data/small/generate_raster.py /tmp/bridge-source.tif
python3 scripts/replay-honua-raster-bridge.py \
  --source /tmp/bridge-source.tif --output results/raster-honua-bridge \
  --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --baseline-container "$BASELINE_CONTAINER" --candidate-container "$CANDIDATE_CONTAINER" \
  --db "$DB_CONTAINER" --attempts 24 --repeats 3 --warm-per-client 2
```
