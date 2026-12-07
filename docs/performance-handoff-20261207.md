# Honua versus GeoServer performance handoff

Updated December 7, 2026 at 02:22 UTC (December 6 in Hawaii). The performance goal is active. The strongest measured wins are a concurrent small-viewport improvement and faster native raster reads. GeoServer still leads both measured raster paths. The four-workload vector lead and the raster milestone both need a calibrated head-to-head run.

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

The guarded HTTP evidence and both product commits are pushed. GeoBench checkout `~/honua-io/perf-geobench-raster-halo-evidence` holds the replay. The follow-up server worktree is `~/honua-io/perf-raster-export-grid-selection`, branch `perf/raster-export-grid-selection`. Its local commit `5d26b13bed0` omits the band NoData projection during ImageServer export selection. Its remote Release publish and two targeted test suites were submitted. Check `/tmp/honua-guarded-http-20261207/grid-release-tests.log` for their outcomes. The planned HTTP replay measures native 256×256 ImageServer and WCS, 512×512 resampled ImageServer, and medium WCS across six balanced run orders. WCS is the unchanged-route control. No HTTP result for this projection change was available at handoff. [Guarded raster HTTP evidence and reproduction](https://github.com/honua-io/geobench/blob/ea4ad2e8e4a6675fd4bd0063799e4d0bf2d19836/docs/evidence/raster-guarded-native-http-20261207/README.md)

## Vector evidence

| Workload | What has been measured | Remaining question |
| --- | --- | --- |
| Small viewport, 35 matches | At 10 VUs the credential candidate raised Honua throughput from 260 to 665 req/s and lowered p95 from 55 to 21.8 ms, winning three of three local pairs. Decrypts per page fell from 1 to 0.282. | Recheck under actual managed KMS and compare both pinned GeoServer versions. |
| Medium viewport, 7,603 matches, 100 returned | The same candidate improved median 10-VU throughput 11.8%, with paired changes from −36.6% to +30.7%. The page and count queries each touched about 2,828 buffers/request. Admission wait p95 was 34.91 ms, pool checkout 0.05 ms. | Test a single-pass count and page through HTTP. Keep small and empty viewports as regression controls. |
| Equality, 9,977 park matches | Both instrumented images built. The first four serial HTTP blocks completed with 450 responses verified. Concurrent measurements and the campaign report were pending. | Collect correctness, time in page/count/admission, throughput and p95. Check the job log before starting another run. |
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

Read the two local reports in `~/honua-io/geobench-feature-dual-smoke-20261207/results/dual-feature-<version>-v1/report.md`. Each has an adjacent `report.json` with exact in-window counts, late completions and preflight records. [Published results, artifact links and reproduction](https://github.com/honua-io/geobench/blob/ba6309dc860850bf388e8dbc4f85cf87a592fd3f/docs/evidence/dual-feature-smoke-20261207/README.md)

## Resume order

1. **Collect the equality run already in progress.** Check `/tmp/geobench-equality-stages-campaign-r2.log` and `~/honua-io/perf-geobench-credential-ab/results/credential-equality-stages-20261207-r2` before launching another job. Expect 16 equality blocks, 24 medium warmups and one source plan. Report verified throughput, p95, and time spent in page, count and connection admission. Server checkouts are `~/honua-io/perf-equality-parent-stages` and `~/honua-io/perf-equality-candidate-stages`. [Committed campaign harness](https://github.com/honua-io/geobench/commit/1e5125bafbfc46877a44205c4ffce606893697e3)
2. **Finish the medium-viewport HTTP A/B.** The diagnostic is implemented and pushed at server commit `97e21e5454f013c4e95bed86359107587ec6f34a` in `~/honua-io/perf-honua-viewport-http`. It opts into the single-pass key/count query for an eligible first page of 100 rows from `public.bench_points` using `GEOBENCH_DIAGNOSTIC_KEY_WINDOW=1`. Control and candidate use the same binary with stage timing off. [Diagnostic server change](https://github.com/honua-io/honua-server/commit/97e21e5454f013c4e95bed86359107587ec6f34a)

   - The remote Release publish was running. Check `/tmp/geobench-viewport-key-window-publish.log` for successful publish and copyback. A dispatcher is waiting to package the image under the shared lock. Check `/tmp/geobench-key-window-image-20261207.log` for the image ID and full server revision.
   - If packaging needs a retry after successful copyback, run the following in `~/honua-io/perf-verified-geoserver-scorecard`. Use the image ID after confirming that the revision matches the candidate.

     ```bash
     /tmp/honua-geobench-with-build-slot-20261206 bash scripts/honua-performance/follow-up/mixed-http/image.sh \
       ~/honua-io/perf-honua-viewport-http/artifacts/perf-managed \
       geobench-viewport-runtime-20261205-4e4xoy \
       97e21e5454f013c4e95bed86359107587ec6f34a geobench-key-window:97e21e5454f
     ```

   - The measurement worker is preparing `scripts/honua-performance/follow-up/bbox/key-window.sh` in that GeoBench checkout. The per-arm toggle and SQL query classifier are in place. The replay checks and private KMS launcher are in progress. Its intended invocation is `/tmp/honua-geobench-with-build-slot-20261206 bash scripts/honua-performance/follow-up/bbox/key-window.sh "$HONUA_IMAGE" results/ogc-key-window-20261207`, with `HONUA_IMAGE` set to the verified image ID. Confirm the runner is present before use. Check exact counts, projected fields, ordered IDs and geometry for medium, small and empty windows. Verify candidate SQL in `pg_stat_statements` using the `__geobench_matched` window-count alias, and retain the medium plan. A medium SQL gain alone does not justify enabling this path for small or empty windows.

3. Run the raster metadata experiment described above. Compare guarded clipping with and without the metadata change using the guarded parent and projection candidate builds with the same dataset, concurrency and source-pixel oracle. Record throughput and p95 for each protocol and every pair.
4. Run the five-pair acceptance suite once the dedicated EC2 system under test has TLS, IMDSv2, a restricted instance profile for the two approved KMS keys, and a separately reserved and calibrated load host with private routing. GeoBench branch `perf/feature-managed-kms-20261206` at 0c852f870018 carries managed-KMS support. Confirm both pinned GeoServer versions and effective admission, resource and cache settings in the artifacts. The dedicated-host measurements are outstanding.

Use the shared build lock for heavy runs. Preserve other agents' worktrees and existing artifacts. Publish verified changes and evidence by branch, with credentials, environment files and raw result directories excluded.
