# Ten-client OGC bounding-box stage timing

Decrypting the saved PostGIS connection string accounted for 85–90% of application time among the slowest 5% of small-box requests in each of three windows. The median window had 7.62 requests concurrently inside decryption. For the medium box, the corresponding share was 31–34% and concurrency was 2.67. Page execution, exact count and the feature query admission queue also contributed to the medium-box tail.

## HTTP results

| Query | Server | HTTP p95 by round (ms) | Responses/s by round |
| --- | --- | ---: | ---: |
| Small | Original | 64.3, 95.4, 74.7 | 209.7, 148.9, 181.3 |
| Small | Instrumented | 99.9, 86.4, 81.1 | 150.2, 164.2, 177.8 |
| Medium | Original | 132.3, 141.8, 133.7 | 96.9, 90.9, 99.4 |
| Medium | Instrumented | 147.0, 210.5, 150.5 | 84.4, 63.5, 87.0 |

The original and instrumented arms each served 600 requests per shape. All 2,400 timed responses and 200 warmups passed the same oracle. The small box returned all 35 matches in 17,273 bytes. The medium box returned the first 100 of 7,603 matches in 46,337 bytes. Each validated response had the expected IDs, order, coordinates, attributes and counts. Only the medium box required a separate count query.

Across the three windows, the instrumented image's median HTTP p95 was 15.7% higher for small and 12.5% higher for medium. Median throughput was 9.4% and 12.9% lower, respectively. The medium instrumented p95 varied from 147 to 210 ms. The paired arm quantifies the observed difference between these two processes under load. Probe cost, process warmup and host variability can all contribute. Use the original image for endpoint comparisons.

## Where the time went

Each cell reports the median of three window statistics. Tail means use the ten slowest HTTP completions in each 200-request window. Stage p95 values use each stage's own ranking. Durations measure elapsed time, including scheduling and asynchronous waits. The complete exclusive partition, inclusive spans and overlap statistics are in the [machine-readable results](stages.json).

| Exclusive stage | Small p50 / p95 (ms) | Medium p50 / p95 (ms) | Small tail mean (ms) | Medium tail mean (ms) |
| --- | ---: | ---: | ---: | ---: |
| Middleware before the handler | 0.69 / 0.96 | 0.87 / 1.42 | 0.70 | 1.02 |
| Collection lookup and access | 0.11 / 0.19 | 0.16 / 0.30 | 0.12 | 0.16 |
| Parse, adapt and validate the feature query | 1.97 / 3.98 | 4.29 / 33.74 | 2.39 | 17.71 |
| Resolve the source reader | 0.96 / 2.54 | 1.52 / 6.72 | 1.17 | 5.72 |
| Apply read security | 0.89 / 1.92 | 1.20 / 7.07 | 1.22 | 3.42 |
| Resolve the bound connection string | 45.20 / 75.95 | 33.07 / 55.56 | 81.46 | 55.30 |
| Wait for feature query admission | 0.00 / 0.00 | 0.00 / 34.91 | 0.02 | 21.16 |
| Check out the feature DB connection | 0.02 / 0.04 | 0.03 / 0.05 | 0.02 | 0.04 |
| Execute page through reader availability | 1.86 / 3.41 | 26.03 / 40.01 | 2.37 | 30.11 |
| Read and materialize page rows | 0.42 / 0.87 | 1.61 / 5.44 | 0.48 | 3.78 |
| Exact count for a full page | — | 19.39 / 36.09 | — | 31.60 |
| Encode the GeoJSON feature collection | 0.39 / 0.60 | 1.53 / 3.88 | 0.44 | 3.04 |
| Execute the result and unwind middleware | 0.41 / 0.66 | 0.64 / 1.25 | 0.43 | 0.79 |

On the small box, the median tail-cohort means were 81.46 ms inside decryption and 91.05 ms inside the application. The complete source read had p50/p95 of 50.33/79.62 ms, of which the feature page took 2.35/4.07 ms. The median HTTP-minus-application duration was 1.83 ms, the p95 was 5.67 ms. On the bound source connection, fixed-gate admission p95 was below 0.01 ms.

On the medium box, the median tail-cohort means were 55.29 ms inside decryption and 168.14 ms inside the application. The complete source read had p50/p95 of 90.00/135.70 ms. The feature page accounted for 28.04/42.61 ms, and exact count for 19.39/36.09 ms. At an arbitrary instant during a window there were on average 2.48 requests in page execution/materialization, 1.75 in count and 0.72 waiting for feature admission, using the median of each window's averages. The median HTTP-minus-application duration was 2.22 ms, the p95 was 5.14 ms. Other metadata work can use connections outside the measured source gate.

## Fixture and next experiment

Honua ran managed Release revision `99531f8e44a` against a 100,000-point deterministic fixture. Two otherwise equivalent containers shared the same dedicated PostGIS database and ran sequentially. Each application container and the database had 4 vCPU and 4 GiB. The configured bound query gate and maximum connection pool size were six. Exact response caching and adaptive admission were disabled. The response used identity encoding, exact counts, ascending ID and no per-feature links. Each of ten HTTP/1.1 clients sent its next request upon completion, with arm and shape order alternating between rounds. Runtime images, filtered configuration and source-binding metadata are in the [runtime receipt](runtime.json). The archived [response oracle](oracle.json.gz) and [raw per-request samples](raw/) accompany the [driver and probe build instructions](../../../scripts/honua-performance/follow-up/ogc-bbox-stages/README.md).

The saved source used a directly bound encrypted connection string and the local AWS-compatible KMS emulator. The decryption span encloses local envelope processing, the awaited managed-key unwrap and continuation scheduling. This measures one deployment configuration. Actual cloud KMS, Vault, managed feature storage and external secret references can have different costs. The persisted key version 2 identifies the envelope format.

Prioritize a paired test of reusing decryption work for identical saved credentials within their authorized lifetime. Exercise credential replacement, revocation, tenancy and concurrent access before interpreting a latency improvement. For the medium box, retain the separate page, exact-count and admission measurements when evaluating any change to SQL or connection handling.
