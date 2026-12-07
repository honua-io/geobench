# Where an equality read spends its time, with and without shared credential authorization

At ten clients, the parent build spent 36.7 ms of a 48.2 ms request waiting for one KMS decryption of the data-source credential. Sharing an authorization between concurrent requests cut that wait to 8.9 ms, raised throughput by 85% to 127% across three pairs and lowered p95 by 43% to 54%. With one client the two builds were equivalent. The page and count queries took 5 to 7 ms together in every measured block, and connection admission stayed under 1 ms. All 3,750 responses matched the source oracle. [Per-block stage timings](equality-stages.csv) · [Block summaries](summary.json) · [Medium-viewport plan capture](medium-plan.json)

| Clients | Build | Verified req/s | p95 ms | Time in application, ms | Credential decryption, ms | Page, ms | Count, ms | Admission, ms | KMS decrypts per request |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Parent | 57.5 | 21.7 | 15.65 | 5.05 | 3.55 | 1.60 | 0.001 | 1.000 |
| 1 | Candidate | 54.0 | 21.9 | 16.66 | 5.43 | 3.89 | 1.67 | 0.001 | 1.000 |
| 10 | Parent | 193.1 | 69.3 | 48.22 | 36.71 | 4.20 | 1.70 | 0.022 | 1.000 |
| 10 | Candidate | 375.8 | 37.9 | 23.25 | 8.88 | 4.83 | 1.99 | 0.236 | 0.383 |

Each cell is the median of three measured blocks. Stage columns are per-request means within a block. Page covers execution through materializing 100 features.

| Clients | Pair | Order | Throughput change | p95 change |
| ---: | ---: | --- | ---: | ---: |
| 1 | 1 | Parent first | +17.8% | −11.4% |
| 1 | 2 | Candidate first | −6.6% | +1.6% |
| 1 | 3 | Parent first | +2.6% | −7.5% |
| 10 | 1 | Parent first | +126.7% | −53.6% |
| 10 | 2 | Candidate first | +94.4% | −46.6% |
| 10 | 3 | Parent first | +85.4% | −42.9% |

Candidate admission p95 reached 4.65 ms in one ten-client block, against a parent maximum of 0.45 ms.

Both builds decrypt the credential once per request when requests do not overlap. That costs about 5 ms of a 16 ms serial request against a KMS emulator on the same host. A managed KMS adds a network round trip to each of those calls. The candidate reduces the cost only when requests arrive together.

After the equality blocks, the parent served one traced medium-viewport request following 24 warmups. PostgreSQL ran the page on a generic plan and the count on a custom plan.

## What ran

The parent is Honua Server `99531f8e44a309934fee865534e728f8b60ea769`. The candidate is `3a8f725a7c767f39dca13f882325ae469244764f`. Both carried the stage-timing patches from the campaign. Each had its own PostGIS copy of the checksummed 100,000-point dataset and both used one LocalStack KMS emulator. The request is an ordered page of 100 of the 9,977 features matching an equality filter.

One client sent 75 warmup requests per arm, then 150 per arm in each of three pairs. Ten clients each sent 15 warmup requests per arm, then 40 per arm in each of three pairs. Every response was checked for status, exact matched count, returned count, attributes, geometry and source-order IDs after its window closed. The load generator shared the host with both stacks, so these figures locate time within a request and are a local diagnostic.

## Reproduction

Follow [the campaign instructions](../../../scripts/honua-performance/follow-up/ogc-bbox-stages/credential/README.md) with the two revisions above.
