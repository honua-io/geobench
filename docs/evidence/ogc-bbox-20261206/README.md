# OGC API Features bounding-box windows

Each row shows a median across blocks and its observed [minimum, maximum]. The paired delta is the median of the second arm minus the first within each round. The relative delta uses the first arm of the same round as its denominator. A single observation has no range.

Each block used ten closed-loop clients, 30 seconds of warmup and 30 seconds of measurement. Native HTTP p95 includes valid in-window responses. Throughput counts those responses per second. SQL times sum PostgreSQL planning and execution across classified statements, divided by all GETs during the SQL window (the one setup GET, in-window completions and drain). They do not measure connection acquisition, application, transfer or client decoding time.

## Honua baseline and GeoServer, 35 matches

3 paired rounds in [recorded order](order.json).

| Metric | Honua baseline | GeoServer | Paired delta | Paired delta (%) |
|---|---:|---:|---:|---:|
| p95 (ms) | 162.08 [88.19, 177.58] | 45.19 [38.54, 63.75] | -123.54 [-132.39, -24.44] | -74.55 [-76.22, -27.72] |
| throughput (req/s) | 97.30 [89.90, 163.93] | 410.67 [334.50, 574.97] | 320.77 [170.57, 477.67] | 356.80 [104.05, 490.92] |
| source SQL (ms/GET) | 1.66 [0.94, 1.78] | 0.84 [0.82, 1.10] | -0.68 [-0.84, -0.10] | -38.34 [-50.69, -10.82] |
| policy and registry (calls/GET) | 5.00 [5.00, 5.00] | 0.00 [0.00, 0.00] | -5.00 [-5.00, -5.00] | -100.00 [-100.00, -100.00] |
| policy and registry (ms/GET) | 0.28 [0.19, 0.32] | 0.00 [0.00, 0.00] | -0.28 [-0.32, -0.19] | -100.00 [-100.00, -100.00] |

## Honua baseline and GeoServer, 7,603 matches

1 paired round in [recorded order](order.json).

| Metric | Honua baseline | GeoServer | Paired delta | Paired delta (%) |
|---|---:|---:|---:|---:|
| p95 (ms) | 246.83 | 173.12 | -73.70 | -29.86 |
| throughput (req/s) | 58.17 | 75.40 | 17.23 | 29.63 |
| source SQL (ms/GET) | 72.88 | 70.65 | -2.23 | -3.06 |
| policy and registry (calls/GET) | 5.00 | 0.00 | -5.00 | -100.00 |
| policy and registry (ms/GET) | 0.28 | 0.00 | -0.28 | -100.00 |

## Honua baseline and Honua candidate, 35 matches

3 paired rounds in [recorded order](order.json).

| Metric | Honua baseline | Honua candidate | Paired delta | Paired delta (%) |
|---|---:|---:|---:|---:|
| p95 (ms) | 71.89 [68.15, 78.11] | 88.68 [77.09, 113.04] | 20.53 [5.20, 34.93] | 30.12 [7.23, 44.72] |
| throughput (req/s) | 200.10 [187.90, 221.13] | 203.40 [130.20, 216.47] | -4.67 [-57.70, 3.30] | -2.11 [-30.71, 1.65] |
| source SQL (ms/GET) | 0.83 [0.76, 0.88] | 0.80 [0.78, 1.25] | 0.02 [-0.03, 0.37] | 2.96 [-4.15, 41.62] |
| policy and registry (calls/GET) | 5.00 [5.00, 5.00] | 4.00 [4.00, 4.00] | -1.00 [-1.00, -1.00] | -20.00 [-20.00, -20.00] |
| policy and registry (ms/GET) | 0.15 [0.13, 0.16] | 0.14 [0.13, 0.18] | -0.01 [-0.01, 0.03] | -5.51 [-8.09, 18.84] |

## Honua baseline and Honua candidate, 7,603 matches

3 paired rounds in [recorded order](order.json).

| Metric | Honua baseline | Honua candidate | Paired delta | Paired delta (%) |
|---|---:|---:|---:|---:|
| p95 (ms) | 289.05 [283.48, 290.34] | 301.89 [299.43, 306.59] | 12.85 [9.08, 23.11] | 4.44 [3.13, 8.15] |
| throughput (req/s) | 50.63 [50.13, 51.60] | 48.70 [47.60, 49.70] | -2.53 [-2.90, -0.93] | -5.05 [-5.62, -1.84] |
| source SQL (ms/GET) | 81.03 [77.69, 81.46] | 87.28 [81.93, 89.25] | 8.22 [0.47, 9.58] | 10.15 [0.58, 12.34] |
| policy and registry (calls/GET) | 5.00 [5.00, 5.00] | 4.00 [4.00, 4.00] | -1.00 [-1.00, -1.00] | -20.00 [-20.00, -20.00] |
| policy and registry (ms/GET) | 0.28 [0.28, 0.29] | 0.25 [0.23, 0.26] | -0.02 [-0.05, -0.01] | -8.62 [-18.07, -3.83] |

## Coverage and interpretation

The 20 measured blocks completed 97,872 in-window and 203 drain responses. All passed the measured checks, including 991 in-window responses with full feature validation. Native HTTP duration was available for 97,872 of the in-window completions. The standard k6 series contained 1 negative clock samples across measured blocks. Each warmup and measurement passed its independent setup oracle. [Fixture fingerprints](fixtures.json)

The 100,000-point source, ten requested attributes, ascending ID order, exact total and identity delivery are shared across arms. The narrow box returns all 35 matches. The medium box returns the first 100 of 7,603 matches. Each application, database and load generator had four CPUs and 4 GiB. The products had fixed six-connection maximums. Each database had statement planning statistics enabled. The two Honua images used matching JIT publication flags. [Arm receipts](arms/) · [Image receipt](images.json)

The host and in-container load generators were uncalibrated. Blocks ran sequentially on persistent warmed stacks, with alternating order inside each repeated comparison. The baseline had already served the cross-product series and a separate diagnostic replay when the candidate comparison started. The candidate had a freshly provisioned database, matching data and its own 30-second warmup before each measurement. The medium cross-product observation has one pair. Normal background activity is present in the database counters. Policy and registry rows cover the Honua field-mask, row-policy and saved-connection queries. GeoServer has no corresponding classified queries in this fixture. The source rows cover the feature page and exact or bounded counts. [Per-block HTTP and SQL](blocks/) · [Reproduce the experiment](../../../scripts/honua-performance/follow-up/bbox/README.md)
