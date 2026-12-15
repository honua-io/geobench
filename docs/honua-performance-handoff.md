# Honua versus GeoServer performance handoff

Updated December 7, 2026 at 04:20 UTC (December 6 in Hawaii). The performance goal is active. On the shared host, Honua now leads GeoServer 3.0.1 on all four measured raster products by 3.2× to 9.5×. On vector, a single-pass page and count raised medium-viewport throughput 48%, and sharing credential authorizations roughly doubled concurrent equality throughput. The four-workload vector lead and the raster milestone both still need a calibrated head-to-head run.

## Acceptance criteria

- For each source-backed OGC API Features workload (small viewport, medium viewport, equality and mixed), Honua must serve at least 25% more correct responses/s than GeoServer with equal or lower p95 in at least four of five alternating fresh-stack pairs. Preserve the existing mixed-query advantage. Score GeoServer 3.0.1 and 3.0.2 separately.
- At four clients, reach halfway from the original native 256×256 Honua raster baseline of 25.6 verified rasters/s to GeoServer's 102.0, or 63.8 verified rasters/s. Use the original matched workload and a calibrated separate load host before claiming this milestone.
- Pin images, use equal resources, disable exact-response caching, verify response content and record per-pair throughput, p95, sample counts and failures. Keep shared-host diagnostic results labeled.

## Raster evidence

Honua Server branch `perf/raster-managed-native-window` (62113a08d64f) samples stored raster blocks in the server and writes the TIFF itself, so PostGIS no longer unions, clips, warps or encodes the window. It builds on guarded block clipping (6bd8c955089a) and the export selection change (5d26b13bed03), which is the control below. Six four-client run orders compared the two builds and GeoServer 3.0.1 on the checksummed coverage. All 2,304 measured responses matched the source raster.

| Product, four clients | Honua control req/s · p95 ms | Honua block sampling req/s · p95 ms | GeoServer req/s · p95 ms |
| --- | ---: | ---: | ---: |
| ImageServer export, native 256×256 | 27.6 · 185.0 | 311.6 · 18.6 | 66.6 · 80.3 |
| WCS, native 256×256 | 28.8 · 164.3 | 290.7 · 17.6 | 89.2 · 66.7 |
| ImageServer export, 100×100 cells to 512×512 | 16.0 · 320.5 | 294.3 · 19.4 | 30.5 · 298.5 |
| WCS, 100×100 cells to 256×256 | 34.2 · 181.2 | 440.2 · 12.3 | 66.9 · 161.7 |

These are medians across run orders. Honua had higher throughput and lower p95 than GeoServer in all 24 pairs. Raster SQL fell from 98–221 ms to 1.7–4.8 ms per request, and ImageServer raster selection now takes about 1 ms. This warm loopback run used different conditions from the 63.8 target. It measures decoded window exports, with no claim about COG range-read performance. [Resampled and native results](https://github.com/honua-io/geobench/blob/487f6ce/docs/evidence/raster-block-sampling-http-20261207/README.md) · [Native-only results](https://github.com/honua-io/geobench/blob/487f6ce/docs/evidence/raster-block-copy-http-20261207/README.md) · [Guarded clipping results](https://github.com/honua-io/geobench/blob/ea4ad2e8e4a6675fd4bd0063799e4d0bf2d19836/docs/evidence/raster-guarded-native-http-20261207/README.md)

The fast path serves an uncompressed, nearest-neighbour, rectangular TIFF window in the coverage CRS from one north-up integer band with a declared NoData value. It declines to the PostGIS pipeline when an output cell centre lies on a source cell edge (an exact 2× reduction, for example), above 4,194,304 source or output cells, and for every other request. Thirty-six PostGIS integration cases pass, ten of which compare its output with the pipeline cell by cell. The pre-PR gate has not run on the branch. Mosaics of several rasters, multiband and floating-point coverages, compressed TIFF, PNG and JPEG still use the PostGIS pipeline.

GeoBench branch `perf/raster-block-copy-evidence` holds the replay (`scripts/replay-block-copy-raster-export.py`) and both evidence directories. The fixture database is retained in Docker volume `gb_raster_native_pg_1207`. A copy of it needs its key ring cleared before Honua will start against a restarted KMS emulator.

## Vector evidence

| Workload | What has been measured | Remaining question |
| --- | --- | --- |
| Small viewport, 35 matches | At 10 VUs the credential candidate raised Honua throughput from 260 to 665 req/s and lowered p95 from 55 to 21.8 ms, winning three of three local pairs. Decrypts per page fell from 1 to 0.282. | Recheck under actual managed KMS and compare both pinned GeoServer versions. |
| Medium viewport, 7,603 matches, 100 returned | The single-pass key window raised 10-client throughput by a median 48.2% and lowered p95 34.2%, clearing the 25% bar in four of five pairs. It cost the small viewport a median 19.6%. The empty viewport was unchanged within a ±30% noise band. | Choose the statement per request so small viewports keep the current page, then build it as product code. The switch is a diagnostic for one table. |
| Equality, 9,977 park matches | At ten clients the credential candidate raised throughput 85% to 127% across three pairs and lowered p95 43% to 54%. The parent spent 36.7 ms of a 48.2 ms request waiting for one KMS decryption. Page and count took 5 to 7 ms together and admission under 1 ms. With one client the builds were equivalent, and each request still paid about 5 ms for its own decryption. | Decide whether a decrypted credential may be reused for a bounded time. That would remove the remaining per-request KMS call. |
| Mixed | With the key window the mix gained a median 39.1% at ten clients and cleared the 25% bar in four of five pairs. | Repeat against both GeoServer versions once the key window is product code. |

The credential test compared server parent 99531f8e44a3 and candidate 3a8f725a7c76 on branch `perf/source-bound-concurrent-decryption`. Twenty-four shared-host KMS-emulator windows returned 76,982 correct responses. Serial results regressed on both viewport sizes. Carry forward tenant isolation, rotation, revocation and concurrent-request checks before considering promotion. [Credential experiment](https://github.com/honua-io/geobench/blob/9afce99/docs/evidence/credential-batching-20261206/README.md) · [Equality stage timings](https://github.com/honua-io/geobench/blob/71a769d/docs/evidence/credential-equality-stages-20261207/README.md) · [Key window over HTTP](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-key-window-http-20261207/README.md) · [Mixed workload evidence](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-mixed-20261205/README.md)

The medium SQL candidate reads matching keys once, calculates the exact count with a window function, then fetches the first 100 projected rows by primary key. It won all 36 medium SQL pairs across two ID layouts, improving runtime 30–53%. The small viewport slowed 19–27%, and empty queries also slowed. Automatic prepared planning switched to a generic plan on execution six. Forcing a custom plan more than doubled medium runtime on the geographically ordered fixture. [Plan-history experiment](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-plan-history-20261207/README.md) · [Page/count experiment](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-page-count-20261207/README.md)

## Latest vector smoke

Both pinned versions completed one fresh-stack pair on the shared host. Ten concurrent clients ran each workload for three measured seconds per server. All 6,635 in-window responses passed the oracle across 16 measurement windows. The table gives correct responses/s and end-to-end p95. Honua ran first against 3.0.1 and second against 3.0.2.

| GeoServer version | Workload | Honua correct req/s | GeoServer correct req/s | Honua p95 ms | GeoServer p95 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| 3.0.1 | Small viewport | 314.00 | 178.33 | 46.25 | 98.46 |
| 3.0.1 | Medium viewport | 74.67 | 45.00 | 176.47 | 287.30 |
| 3.0.1 | Equality | 209.33 | 161.00 | 66.08 | 109.64 |
| 3.0.1 | Mixed | 136.33 | 84.33 | 116.67 | 208.35 |
| 3.0.2 | Small viewport | 160.33 | 211.00 | 104.73 | 87.55 |
| 3.0.2 | Medium viewport | 58.00 | 49.00 | 229.49 | 239.07 |
| 3.0.2 | Equality | 134.67 | 194.00 | 111.70 | 80.81 |
| 3.0.2 | Mixed | 106.67 | 95.00 | 151.98 | 193.72 |

Honua cleared the throughput and p95 thresholds in all four individual 3.0.1 windows. Against 3.0.2, Honua trailed on small and equality, and led by 18% on medium and 12% on mixed. None of the 3.0.2 windows cleared the 25% threshold. Version and run order changed together, and Honua's own throughput varied substantially. Attribution requires alternating the order within each version. Both reports label these runs diagnostic and lack generator calibration.

The [December 7 evidence](https://github.com/honua-io/geobench/blob/ba6309dc860850bf388e8dbc4f85cf87a592fd3f/docs/evidence/dual-feature-smoke-20261207/README.md) includes results, artifacts and reproduction steps. By default, the reproduction script writes `report.md` and `report.json` under `results/dual-feature-reproduction/<version>/`. The JSON includes exact in-window counts, late completions and preflight records.

## Resume order

1. **Take the raster fast path toward a pull request.** Run `scripts/ci/pre-pr-check.sh` on `perf/raster-managed-native-window` and split the two files to the size budget if the gate asks. Then extend the sampler to the cases that still use PostGIS, in order of traffic: mosaics of several rasters, multiband and floating-point bands, and exact integer reductions.
2. **Turn the key window into product code.** Route a first page through the single-pass statement only when the page is likely to fill, keep the current page for small and empty viewports, and repeat the five-pair HTTP comparison with small, empty, medium and mixed workloads.
3. **Decide the credential policy.** The candidate on `perf/source-bound-concurrent-decryption` only shares an authorization between requests that overlap. Each isolated request still makes one KMS call. Carry forward tenant isolation, rotation, revocation and concurrent-request checks before promoting it, and decide separately whether bounded reuse is acceptable.
4. Run the five-pair acceptance suite once the dedicated EC2 system under test has TLS, IMDSv2, a restricted instance profile for the two approved KMS keys, and a separately reserved and calibrated load host with private routing. GeoBench branch `perf/feature-managed-kms-20261206` at 0c852f870018 carries managed-KMS support. Confirm both pinned GeoServer versions and effective admission, resource and cache settings in the artifacts. Include the four raster products. The dedicated-host measurements are outstanding.

Use the shared build lock for heavy runs. Preserve other agents' worktrees and existing artifacts. Publish verified changes and evidence by branch, with credentials, environment files and raw result directories excluded.
