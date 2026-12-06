# OGC API Features mixed latency by request shape

Three paired repetitions compared source-backed Honua `99531f8e44a` (managed JIT) with GeoServer 3.0.1 on the same seed-42 corpus of 100,000 points. Each application and its dedicated PostgreSQL 17.11/PostGIS 3.5.7 database had four CPUs and 4 GiB. Each server’s configured source-pool ceiling was six connections. All rows used 10 k6 VUs, 30 seconds warmup and 30 seconds measurement, identity encoding, exact matched counts and no exact-response cache. This local diagnostic measures these two configurations. The generator shared the host, and the short windows do not qualify for a publication comparison.

## Where the requests spend the tail

The small-box response returned all 35 matching points. Each mixed response returned 100 ID-sorted points with ten attributes and geometry in OGC:CRS84. The medium bbox matched 7,603 points (40% of the mix), equality matched 9,977 (30%), range matched 32,108 (20%), and prefix matched 11,112 (10%).

Each cell is a nearest-rank native HTTP p95 in milliseconds for that repetition. The last column counts medium-box requests among all requests at or above that repetition’s mixed p95. These durations cover sending, waiting and receiving in k6. The standalone equality and small bbox columns use their own dedicated 10-VU runs.

| Attempt | Standalone small bbox | Standalone equality | All mixed | Medium bbox | Equality | Range | Prefix | Medium bbox / mixed tail |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| pair1-geoserver | 66.61 | 117.17 | 374.83 | 464.01 | 177.60 | 190.51 | 230.83 | 86/89 |
| pair1-honua | 131.75 | 139.18 | 149.54 | 164.64 | 102.68 | 105.72 | 100.42 | 162/165 |
| pair2-geoserver | 54.95 | 154.27 | 216.46 | 241.79 | 94.13 | 98.42 | 128.69 | 132/132 |
| pair2-honua | 103.22 | 110.71 | 144.77 | 159.40 | 100.94 | 100.78 | 92.30 | 171/173 |
| pair3-geoserver | 46.40 | 65.32 | 128.76 | 170.75 | 60.05 | 68.04 | 87.24 | 233/234 |
| pair3-honua | 60.23 | 61.26 | 102.36 | 111.93 | 71.99 | 72.89 | 70.52 | 232/234 |

Across all three repetitions, medium boxes accounted for 565 of 572 upper-tail requests on Honua and 451 of 455 on GeoServer. GeoServer served the small box faster in every pair. Mixed p95 varied across repetitions on both servers, particularly GeoServer (129–375 ms).

## CPU and database sessions

Docker CPU percentages are per container, with 100% equal to one CPU. Each cell shows the median of snapshots taken during the small-box row and the mixed row, respectively. The extractor matches the row’s activity tag and trims two seconds from both ends of its valid measured HTTP time range. Active source sessions are PostgreSQL client backends executing a query whose text mentions `bench_points`. Sampling at this frequency detects sustained pressure but cannot measure an individual request's time in queue.

| Attempt | Samples, small / mixed | DB CPU %, small / mixed | API CPU %, small / mixed | Active source sessions, small / mixed |
|---|---:|---:|---:|---:|
| pair1-geoserver | 5 / 5 | 75.8 / 372.8 | 378.2 / 112.9 | 0.0 / 5.0 |
| pair1-honua | 6 / 6 | 44.4 / 338.9 | 111.5 / 128.6 | 0.0 / 1.0 |
| pair2-geoserver | 5 / 6 | 90.3 / 399.0 | 406.3 / 122.6 | 1.0 / 5.0 |
| pair2-honua | 5 / 5 | 47.9 / 329.9 | 120.4 / 136.4 | 0.0 / 2.0 |
| pair3-geoserver | 5 / 5 | 99.7 / 390.4 | 401.4 / 124.8 | 1.0 / 5.0 |
| pair3-honua | 5 / 6 | 50.0 / 315.6 | 131.1 / 146.4 | 0.0 / 1.5 |

The session counter can undercount Honua. In the 27 logged Honua page statements the first `bench_points` appears at character 4,923–5,219, compared with character 184 in all 28 GeoServer page statements. Running `postgres -C track_activity_query_size` in the pair-3 GeoServer database container returned 1024 bytes. Both arms used the same PostGIS digest and command configuration. This limit hides the table name in the Honua page statements from the observer’s substring filter. The session column therefore cannot establish a cross-server difference in simultaneous source work or independently confirm the configured six-connection cap. The CPU columns come from Docker.

## What the plans show

The original auto_explain logs cover the full-corpus preflight and its one-second, one-VU equality workload. Tracing ended before the separate six-second pressure probe and timed rows. The following examples are from pair 1. Plan row and width fields are estimates. The oracle provides the actual matched and returned counts. [Numbered plan excerpts](source-plans.txt)

| SQL operation | Honua | GeoServer |
|---|---|---|
| Small bbox, 35 returned | One page query, bitmap GiST followed by ID sort, 21 estimated rows. Logged duration 2.181 ms. | Bounded count 1.359 ms and page 0.889 ms, each using a GiST index scan and ID sort with one estimated row. |
| Medium bbox, 100 of 7,603 | Ordered page via parallel primary-key scan and `Gather Merge`, 6,724 estimated rows before limit, 48.438 ms. Separate parallel bitmap count, 45.244 ms. | Bounded count 19.880 ms, full count 16.760 ms, sorted page 19.488 ms. All three use a bitmap scan with 436 estimated rows. The explicit bbox condition and the bbox index condition generated by `ST_Intersects` both appear in the index plan. |
| Prefix, exact full count | `varchar_pattern_ops` index-only scan over [`feature_1`, `feature_2`), 3.088 ms. | Same index over [`feature`, `featurf`) with a LIKE recheck, 34.292 ms. |

Both requests sent the same CQL2 text `feature_name LIKE 'feature\_1%'` (one backslash, URL-encoded as `%5C`). Honua preserved the escape in its SQL pattern. GeoServer sent `feature_1%`, in which the underscore matches any character. Every generated name has the form `feature_<integer>`, so both servers passed the corpus oracle. A name such as `featureX123` would distinguish the predicates. This warrants a separate correctness/selectivity fixture. Prefix accounts for one request in ten and the medium bbox dominates the measured tail.

For the medium bbox, the example source statements took a summed 93.682 ms on Honua and 56.128 ms on GeoServer. The measured concurrent mixed p95 went in the opposite direction. GeoServer’s shift from an API-heavy narrow workload toward four DB CPUs on the mix, its repeated spatial scans and its low cardinality estimate are candidates for a concurrency trace with actual rows and buffers. The evidence does not assign an HTTP latency fraction to any one operation.

For the narrow case, the logged source statement durations totaled about 2.2 ms on both servers. Honua’s complete pair-1 SQL trace also recorded 81 field-mask policy lookups, 27 row-level policy lookups and 27 connection-record lookups alongside 27 page reads. This makes policy/connection lookup frequency and application CPU worth measuring on a selective request. Those counts span all probe shapes. They do not establish the cost of one narrow request.

## Reproduction

Run the following command from the repository root. It verifies each measured per-shape count, total valid completions, throughput, and the native HTTP p50/p95/p99 against the exact values in the six original attempt rows, then prints both tables.

```bash
python3 docs/evidence/ogc-mixed-20261205/analyze.py
```

The gzip CSV contains one row per valid measured mixed HTTP request, retaining the attempt, request shape and unrounded duration. The receipt contains the source SHA-256 values, original aggregates, standalone p95 values and aligned snapshots. Where the full local campaign is available, regenerate the two data files into an empty directory and compare them byte-for-byte.

```bash
evidence=docs/evidence/ogc-mixed-20261205
scratch=$(mktemp -d)
python3 "$evidence/analyze.py" --extract results/dec05-gs301-v1 --directory "$scratch"
cmp "$evidence/mixed-http.csv.gz" "$scratch/mixed-http.csv.gz"
cmp "$evidence/receipt.json" "$scratch/receipt.json"
```
