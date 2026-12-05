# Fixed-arrival Honua scaling on a warm point layer

In a mixed OGC Features workload, one and two Honua replicas with the same total resources completed all 60 scheduled requests/s. At 320/s, the six configurations completed 33–54% of scheduled requests. The client dropped the rest before dispatch, and every returned HTTP response passed validation. Adding database CPU consistently reduced PostgreSQL quota throttling. Request latency on the shared host still varied substantially between identical configurations.

## Source connections and replica count

The database had one CPU. Honua had two CPUs and 1 GiB in total. The single replica received the whole allowance. Each of two replicas received one CPU, 512 MiB, and half of the total source pool and query-admission limits. Pool size and admission changed together. Both replicas shared the same PostGIS instance. [Per-run counts, timings, routing and CPU counters](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-admission-20261204/runs.json)

| Honua replicas | Total source slots | 60/s p95 ms | 160/s valid % A / B | 160/s p95 ms A / B | 320/s valid % A / B | 320/s p95 ms A / B |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4 | 34 | 71.9 / 100.0 | 1,006 / 157 | 40.6 / 53.8 | 868 / 588 |
| 1 | 6 | 31 | 77.7 / 89.0 | 854 / 716 | 42.2 / 43.4 | 754 / 770 |
| 1 | 8 | 84 | 88.2 / 87.5 | 700 / 830 | 46.1 / 45.8 | 692 / 838 |
| 2 | 4 | 37 | 87.1 / 100.0 | 780 / 486 | 41.5 / 48.2 | 1,191 / 1,097 |
| 2 | 6 | 120 | 71.4 / 95.7 | 1,631 / 997 | 33.3 / 49.3 | 1,965 / 1,192 |
| 2 | 8 | 42 | 82.4 / 80.2 | 1,033 / 1,305 | 46.1 / 46.7 | 1,085 / 1,108 |

Valid percentage uses successful, validated responses divided by all scheduled iterations, including those k6 dropped before dispatch when all 80 virtual users were occupied. HTTP p95 covers dispatched requests. Pass B reversed the order of the six configurations. Only pass B included 60/s. Each reported cell comes from a 12-second interval. [Workload and response checks](arrivals.js)

At 60/s, every configuration completed all scheduled arrivals and p95 ranged from 31 to 120 ms. At 320/s, only 33.3–53.8% completed. The 30 matrix intervals produced 44,753 valid HTTP responses, zero 503s, zero other invalid or failed responses, and 28,707 missed starts. The two replicas split all dispatched requests evenly to within one. At 320/s, PostgreSQL exhausted its CPU quota in 57–98% of sampled scheduling periods. k6 showed zero CPU-throttled periods during its sampled intervals in the reverse pass at that rate. The 80-client ceiling also limited offered work reaching the server.

Repeat variability matters for sizing. One replica with four source slots completed 72% and 100% of the 160/s schedule. Its p95 moved from 1,006 to 157 ms. One replica with eight slots completed 88% in both repeats. The best-performing gate size and replica count changed between passes. Monitor admission waits, successful completions against offered load and tail latency when choosing a limit.

## Doubling the database CPU quota

One Honua replica kept two CPUs and eight source slots. The same healthy application, nginx proxy, warm database and 80-virtual-user generator configuration served all four arms. The PostgreSQL CPU quota changed in place in the order 1, 2, 2, 1. Each arm started with five seconds at 160/s and then ran a fresh 12-second measurement at 160/s. The gate was sampled directly from the application roughly every two seconds. [Per-arm samples](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-admission-20261204/runs.json)

| Arm | DB CPUs | Valid requests | k6 drops | HTTP p95 ms | DB CPU seconds | Peak sampled gate queue depth |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| C1 | 1 | 1,749 | 172 | 682 | 12.3 | 66 |
| C2 | 2 | 1,921 | 0 | 227 | 15.0 | 13 |
| C3 | 2 | 1,792 | 129 | 701 | 14.8 | 64 |
| C4 | 1 | 1,776 | 145 | 639 | 12.8 | 68 |

PostgreSQL was throttled in 82% and 84% of scheduling periods at one CPU, and 3% in each two-CPU interval. The two-CPU runs completed 100% and 93% of arrivals, compared with 91% and 92% at one CPU. The two-CPU p95 readings were 227 and 701 ms. Peak sampled gate queues were 13 and 64 waiters respectively, against a limit of eight active queries. All four intervals recorded zero gate failures and timeouts at the sampled points. The reduction in database throttling reproduced. A predictable end-to-end latency improvement requires longer measurements on a quiet host, including time spent waiting to enter the gate.

## What PostgreSQL did for name prefixes

A separate single-client probe captured actual SQL on the release image for three escaped CQL2 prefixes, requesting the first 100 rows in ID order. After eight warm-up cycles through all three prefixes, the ninth cycle was logged. PostgreSQL requests 101 rows to determine page continuation. Each response's ordered IDs agreed with an independent enumeration of IDs 1 through 100,000. All three full feature arrays also matched between planner modes. [SQL, bindings, plans and response digests](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-admission-20261204/prefix-plans.json)

| Literal prefix | Executed access path in both modes | Work before limit | Shared-buffer hits | SQL ms auto / custom |
| --- | --- | --- | ---: | ---: |
| `feature_1` | Primary key in ID order | 88 rows discarded | 8 | 1.400 / 1.388 |
| `feature_42` | Primary key in ID order | 4,188 rows discarded | 141 | 4.741 / 4.401 |
| `feature_987` | Scan of the name index, then ID sort | 111 index candidates | 28 | 6.064 / 5.154 |

The fixture already has `idx_bench_points_name` with `varchar_pattern_ops`. PostgreSQL used it for the rare prefix in both planner modes. These six plans support keeping the existing index and profiling property projection and payload construction next. Each timing represents one logged statement. The diagnostic also counted configuration-generation, registered-connection, row-policy and field-mask statements on every request. The release combines the two policy statements into one Npgsql batch. [Executed statements](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-admission-20261204/prefix-plans.json) · [Batched policy read in the release](https://github.com/honua-io/honua-server/blob/786dc6e/src/Honua.Db/Postgres/Features/Authorization/PostgresRlsPolicyStore.Combined.cs#L125-L158) · [Property-construction experiment](../output/README.md)

## Reproduction and interpretation

- Use the [GeoBench fixture and private-stack setup](../../../docs/honua-viewport-planning.md#reproducing-the-measurements), `HONUA_STORAGE_PROFILE=source`, and the [baseline settings](../../../docker-compose.yml). The 100,000-point seed-42 fixture SQL had SHA-256 `152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276`. Honua served `public.bench_points` with `OmitWhenExpensive`, exact response caching disabled, and fixed query admission with anonymous pressure rejection disabled. The database and application each had 1 GiB total memory. A single replica's pool minimum was two and each of two replicas had a minimum of one. The release remained unmodified.
- Pin Honua to `ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2` (revision `786dc6e`), PostgreSQL to `postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6`, nginx to `nginx@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10`, and k6 to `grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755`.
- For the prefix diagnostics, use one CPU each for Honua and PostGIS. Set the role's `plan_cache_mode` to `auto` then `force_custom_plan`, restarting Honua for each. Log plans with `auto_explain`, `log_analyze=on`, `log_buffers=on`, `log_timing=off` and a zero duration threshold. Request `/ogc/features/collections/1/items` with `f=json`, `limit=100`, `filter-lang=cql2-text` and a URL-encoded filter such as `feature_name LIKE 'feature\_987%'`.
- For load tests, remove `auto_explain` from role preload settings and set `ALTER ROLE geobench IN DATABASE geobench SET plan_cache_mode = 'force_custom_plan'` before starting fresh Honua instances. This explicitly holds the planner mode fixed across configurations and measures the released image with that role setting. Keep PostgreSQL warm. Recreate Honua and nginx for each combination of replica and source-slot counts, setting both `HONUA_MAX_CONNECTION_POOL_SIZE` and `HONUA_MAX_CONCURRENT_QUERIES` to the per-replica count. nginx uses one worker, 0.5 CPU, 64 MiB, upstream round robin, HTTP/1.1 with 32 idle keepalive connections, and upstream Host `honua`.
- The matrix's first pass used replica/slot pairs `1/4, 2/6, 1/8, 2/4, 1/6, 2/8`. Reverse this sequence for pass B. Warm each configuration at 160/s for 5 seconds. Measure 160 then 320/s for 12 seconds each in A, and 60, 160 then 320/s in B. Start a new 2-CPU/768-MiB k6 container for every invocation using `SERVER=honua`, `HONUA_URL=http://proxy:8080`, `RATE` and `DURATION`. Mount the checkout at `/benchmark` and run `k6 run --summary-export /evidence/result.json /benchmark/scripts/honua-performance/admission/arrivals.js` with a writable evidence mount. Each ten started iterations comprise four bounding boxes, three equalities, two ranges and one prefix. Iteration index determines arguments, so repeats share the same query sequence for the portion dispatched. Each response check covers status 200, GeoJSON collection shape, limit and predicate on the returned features. Empty results pass. The prefix diagnostics above checked completeness independently.
- Container CPU deltas span k6 startup, the measurement, draining in-flight requests and shutdown. Each record includes its observed time window. Throttled-period counts come from Linux CFS quota accounting. k6 CPU was sampled in B and in the database-CPU comparison. The latter also sampled `/monitoring/metrics/connection-pool` directly, bypassing nginx routing counters. The shared Docker Desktop/WSL2 host reported 18 logical CPUs and 39.2 GiB of RAM. CPU affinity was unrestricted. Sustained behavior on dedicated hardware, changes in dataset size or distribution, multiple database nodes, and production traffic mixes need separate measurements.
