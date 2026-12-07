# Honua versus GeoServer performance handoff

Updated December 7, 2026 at 02:17 UTC (December 6 in Hawaii). The performance goal is active. The strongest measured wins are a concurrent small-viewport improvement and faster native raster reads. GeoServer still leads both measured raster paths. The four-workload vector lead and the raster milestone both need a calibrated head-to-head run.

## Acceptance criteria

- For each source-backed OGC API Features workload (small viewport, medium viewport, equality and mixed), Honua must serve at least 25% more correct responses/s than GeoServer with equal or lower p95 in at least four of five alternating fresh-stack pairs. Preserve the existing mixed-query advantage. Score GeoServer 3.0.1 and 3.0.2 separately.
- At four clients, reach halfway from the original native 256×256 Honua raster baseline of 25.6 verified rasters/s to GeoServer's 102.0, or 63.8 verified rasters/s. Use the original matched workload and a calibrated separate load host before claiming this milestone.
- Pin images, use equal resources, disable exact-response caching, verify response content and record per-pair throughput, p95, sample counts and failures. Keep shared-host diagnostic results labeled.

## Raster evidence

Six local four-client run orders compared the Honua empty-window fix (5703941523ba) with guarded block clipping (6bd8c955089a) and GeoServer 3.0.1. Honua used PostGIS. GeoServer served the same source GeoTIFF through WCS. For the native export comparison, Honua served ImageServer export and GeoServer served the matched window through WCS. The harness checked 1,152 measured responses and 288 warmups. The seam and partial-edge fixtures matched the source, including 16,384 valid and 49,152 masked pixels in the partial window. Clipping reduced the four-block input from 262,144 to 67,600 pixels.

| Matched 256×256 window | Honua control req/s · p95 ms | Honua guarded req/s · p95 ms | GeoServer req/s · p95 ms |
| --- | ---: | ---: | ---: |
| Native export | 12.30 · 425.7 | 16.65 · 281.9 | 47.16 · 107.2 |
| WCS | 16.05 · 336.9 | 25.43 · 203.4 | 44.56 · 109.4 |

These are medians across run orders. Paired throughput improved 34.9% for native export and 64.6% for WCS. Paired p95 fell 31.6% and 39.6% respectively, with improvements in all six orders. This warm loopback experiment used different conditions from the 63.8 target. It measures decoded window exports, with no claim about COG range-read performance.

The next raster experiment tests the cost of redundant metadata reads from ImageServer raster selection. Metadata took 71.08 ms/request on ImageServer versus 0.77 on WCS. Whole-request parent-TOAST hits were about 5,813 versus 30 per request. Attribute the reads to individual SQL statements before changing the projection. Preserve legacy metadata fallback, NoData, affine transforms, selection order and masks. Recheck just-outside, partial, seam, single-block, wide, resampled, skewed and multiband controls against source pixels, then repeat the full HTTP comparison.

Full local HTTP evidence is in `~/honua-io/perf-geobench-raster-halo-evidence/docs/evidence/raster-guarded-native-http-20261207/README.md`. The full HTTP evidence is committed locally at ea4ad2e8e4a on GeoBench branch `perf/raster-guarded-native-window-evidence`; checks and push were pending at this snapshot. Both product commits were already pushed. The follow-up server worktree is `~/honua-io/perf-raster-export-grid-selection`, branch `perf/raster-export-grid-selection`. Local commit `5d26b13bed0` omits the band NoData projection during ImageServer export selection. Its Release publish and two targeted test suites were submitted. Check `/tmp/honua-guarded-http-20261207/grid-release-tests.log` before starting another build. Full HTTP verification for this change is still due. Earlier guarded SQL evidence is on GeoBench branch `perf/raster-guarded-native-window-evidence` at c783800. The prior metadata optimization at server commit 3c69460caee is distinct from this proposed projection change.

## Vector evidence

| Workload | What has been measured | Remaining question |
| --- | --- | --- |
| Small viewport, 35 matches | At 10 VUs the credential candidate raised Honua throughput from 260 to 665 req/s and lowered p95 from 55 to 21.8 ms, winning three of three local pairs. Decrypts per page fell from 1 to 0.282. | Recheck under actual managed KMS and compare both pinned GeoServer versions. |
| Medium viewport, 7,603 matches, 100 returned | The same candidate improved median 10-VU throughput 11.8%, with paired changes from −36.6% to +30.7%. The page and count queries each touched about 2,828 buffers/request. Admission wait p95 was 34.91 ms, pool checkout 0.05 ms. | Test a single-pass count and page through HTTP. Keep small and empty viewports as regression controls. |
| Equality, 9,977 park matches | The staged equality candidate completed its remote Release publish and copyback. The dispatcher schedules the run through the shared build lock. | Collect correctness, time in page/count/admission, throughput and p95. Check the job log before starting another run. |
| Mixed | Of 572 tail requests, 565 were medium viewports, which accounted for 40% of traffic. | Repeat the same mix after any medium-path change and confirm the existing advantage survives. |

The credential test compared server parent 99531f8e44a3 and candidate 3a8f725a7c76 on branch `perf/source-bound-concurrent-decryption`. Twenty-four shared-host KMS-emulator windows returned 76,982 correct responses. Serial results regressed on both viewport sizes. Carry forward tenant isolation, rotation, revocation and concurrent-request checks before considering promotion. [Credential experiment](https://github.com/honua-io/geobench/blob/9afce99/docs/evidence/credential-batching-20261206/README.md) · [Mixed workload evidence](evidence/ogc-mixed-20261205/README.md)

The medium SQL candidate reads matching keys once, calculates the exact count with a window function, then fetches the first 100 projected rows by primary key. It won all 36 medium SQL pairs across two ID layouts, improving runtime 30–53%. The small viewport slowed 19–27%, and empty queries also slowed. Automatic prepared planning switched to a generic plan on execution six. Forcing a custom plan more than doubled medium runtime on the geographically ordered fixture. [Plan-history experiment](evidence/ogc-plan-history-20261207/README.md) · [Page/count experiment](evidence/ogc-page-count-20261207/README.md)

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

Read the two local reports in `~/honua-io/geobench-feature-dual-smoke-20261207/results/dual-feature-<version>-v1/report.md`. Each has an adjacent `report.json` with exact in-window counts, late completions and preflight records. [Pinned smoke driver](https://github.com/honua-io/geobench/blob/c2df464dc603fd326e380fa39ee7d505d09fb39d/docs/evidence/dual-feature-smoke-20261207/reproduce.sh)

## Resume order

1. Inspect existing jobs and worktrees before acquiring the shared build lock. Both dual-version smoke reports are complete and both saved-source binding checks passed. The smoke evidence owner is finishing checks and publishing the compact artifacts. Smoke checkout is `~/honua-io/geobench-feature-dual-smoke-20261207`, branch `perf/dual-version-feature-smoke-20261207`; inspect `docs/evidence/dual-feature-smoke-20261207/`. Equality worktrees are `~/honua-io/perf-equality-parent-stages` and `~/honua-io/perf-equality-candidate-stages`. The equality dispatcher is already running and checks the successful candidate copyback receipt before entering the global queue. Check `/tmp/geobench-equality-candidate-publish-r2.log` and `/tmp/geobench-equality-stages-campaign-r2.log`. In `~/honua-io/perf-geobench-credential-ab/results/credential-equality-stages-20261207-r2`, expect 16 equality blocks, 24 medium warmups and one real source plan. The smoke logs are `/tmp/honua-dual-feature-3.0.1-v1.log` and `/tmp/honua-dual-feature-3.0.2-v1.log`. A started publish or a smoke pass alone cannot establish a speedup.
2. Run the medium HTTP A/B on server branch `perf/viewport-http-diagnostic` in `~/honua-io/perf-honua-viewport-http`. The starting commit is 3a8f725a7c76. At handoff, the SQL exercise had finished and the HTTP candidate still needed implementation. Start in `PostgresStorageMappedFeatureReader.cs` (`QueryCoreAsync`) and its paging partial. Gate the diagnostic to the eligible first page with default primary-key order and simple bbox. Reuse existing spatial-plan eligibility and matched-total handling. Run both arms from one image, with stage instrumentation disabled on both. Check exact counts, projection, ordered IDs, geometry and empty-page behavior on every response. Verify via pg_stat_statements that the chosen query actually executed and capture the warmed medium plan. Reuse `scripts/honua-performance/follow-up/ogc-bbox-stages/replay.mjs` in the credential harness. Preserve the control if the cheap cases regress.
3. Run the raster metadata experiment described above. Compare guarded clipping with and without the metadata change under the same server binary, dataset, concurrency and source-pixel oracle. Record throughput and p95 for each protocol and every pair.
4. Run the five-pair acceptance suite once the dedicated EC2 system under test has TLS, IMDSv2, a restricted instance profile for the two approved KMS keys, and a separately reserved and calibrated load host with private routing. GeoBench branch `perf/feature-managed-kms-20261206` at 0c852f870018 carries managed-KMS support. Confirm both pinned GeoServer versions and effective admission, resource and cache settings in the artifacts. The dedicated-host measurements are outstanding.

Use the shared build lock for heavy runs. Preserve other agents' worktrees and existing artifacts. Publish verified changes and evidence by branch, with credentials, environment files and raw result directories excluded.
