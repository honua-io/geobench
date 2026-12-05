# Honua feature-query performance, December 4, 2026

The first change to test is to let PostgreSQL plan a bounded, ID-ordered point query using the actual viewport. On Honua release candidate `786dc6e`, that one setting cut median request latency from **13.81 to 5.13 ms** for 5° viewports and from **18.79 to 5.08 ms** for 30° viewports. The same 100 features came back in the same order. At ten concurrent clients the mixed workload averaged 135 requests/s with automatic planning and 271 with custom planning. The existing Honua read batch provides a place to scope this change to eligible requests. [Measurements and executed plans](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

Subsequent PostGIS probes measured two additional opportunities in feature-property serialization and vector tile retries. [Output and concurrency follow-up](../scripts/honua-performance/output/README.md) A fixed-arrival follow-up compared source connection limits, replica counts and database CPU quotas, and recorded executed plans for three name prefixes. [Admission, database CPU and prefix results](../scripts/honua-performance/admission/README.md)

The implementation follow-up compares the scoped planner, feature output, dense tile and outbox changes against their common server baseline. [Implementation and verification results](honua-performance.md)

## Where Honua lost throughput

The November 27 and December 2 candidate jobs used GeoBench `7c0fe4c`. The December 3 and 4 jobs used `99e5d4b` and repeated the December 2 Honua image. All used 100,000 seed-42 points, the baseline cache policy, six source connections, fixed admission, and `OmitWhenExpensive` for OGC counts. Each value below is the reported median of three 60-second measurements. Honua, PostgreSQL and k6 shared a four-vCPU runner. [November 27](https://github.com/honua-io/geobench/actions/runs/46054944490) · [December 2](https://github.com/honua-io/geobench/actions/runs/46831459650) · [December 3](https://github.com/honua-io/geobench/actions/runs/47101796812) · [December 4](https://github.com/honua-io/geobench/actions/runs/47397265958)

| Requests/s | Nov 27 · 83127df | Dec 2 · 786dc6e | Dec 3 · 786dc6e | Dec 4 · 786dc6e |
| --- | ---: | ---: | ---: | ---: |
| 0.1° viewport, 10 clients | 1,569.5 | 2,166.3 | 1,786.2 | 2,183.0 |
| 5° viewport, 10 clients | 686.1 | 258.8 | 195.1 | 272.9 |
| 30° viewport, 10 clients | 751.5 | 169.9 | 125.8 | 177.1 |
| Equality filter, 10 clients | 691.9 | 666.9 | 508.5 | 678.8 |
| Mixed, 1 client | 214.1 | 158.7 | 123.4 | 152.4 |
| Mixed, 10 clients | 592.1 | 399.3 | 301.1 | 398.3 |
| Mixed, 50 clients | 620.0 | 406.5 | 304.0 | 397.7 |
| Mixed, 100 clients | 604.9 | 411.1 | 303.4 | 389.8 |

On the same harness revision, small-viewport throughput rose 38%, while medium and large throughput fell 62% and 77%. Run-to-run variation was substantial, but all three runs of the newer image showed the same split. Bounding boxes account for 40% of the mixed workload. On December 4, going from 10 to 100 clients raised p95 from 43.7 to 291.7 ms while throughput stayed near 400 requests/s. That is a reason to reduce work per request before raising connection limits. [Mixed workload](../src/tests/concurrent.js)

## What PostgreSQL executed

Honua asks for up to 101 rows in primary-ID order to serve a page of 100 and determine whether there is a next page. The spatial bounds, limit and offset are parameters. On the warmed connection PostgreSQL reused a generic plan estimating 10 matches for every New York viewport. That estimate works for the smallest window. For the largest, the database read 12,680 matching rows through the spatial index and sorted to get the first 101.

With the bound values available to the planner, PostgreSQL used the spatial index for the small window. For the medium and large windows it walked the primary key in order, checked the spatial predicate and stopped at the 101st match. The New York data statements below were logged by PostgreSQL while Honua served real HTTP requests. Buffer counts are top-level shared-buffer hits and the times cover SQL execution. [SQL, bindings and six plans](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

| New York viewport | Matching rows fed to default sort | Default buffer hits | Custom buffer hits | Default SQL ms | Custom SQL ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0.1° | 7 | 12 | 12 | 0.138 | 0.141 |
| 5° | 7,438 | 2,819 | 51 | 10.030 | 1.664 |
| 30° | 12,680 | 3,031 | 29 | 14.847 | 1.156 |

Between the two candidate revisions, Honua enabled Npgsql auto-prepare on eligible pooled connections. The inspected server trunk still defaults to 128 automatically prepared statements and a minimum of two uses. PostgreSQL can switch a prepared statement to a generic plan after comparing its estimated cost with the first five custom plans. The replay establishes that this choice affects the newer image. Other changes also landed between the two releases. [Honua change](https://github.com/honua-io/honua-server/commit/d0be187629a05f5ced7cff7d4c0b003c55199c36) · [Data source defaults on inspected trunk](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Db/Postgres.Shared/Features/Infrastructure/PostgresDataSourceFactory.cs#L339-L346) · [PostgreSQL prepared-plan selection](https://www.postgresql.org/docs/17/sql-prepare.html)

## Controlled HTTP replay

The private Compose stack ran the December 4 Honua and PostGIS image digests with one CPU and 1 GiB per service on a shared development host. The generated SQL matched the candidate fixture SHA-256. The Honua adapter published the layer and the captured data query read `public.bench_points`. Across four arms the only intervention was the database role's `plan_cache_mode`, applied to fresh app connections after each Honua restart. PostgreSQL stayed warm. The arm order was automatic, custom, custom, automatic. The diagnostic plan logging ran separately from the timings.

One persistent HTTP client requested the first 100 features at each of the five benchmark hotspots for each width. The centers were fixed for repeatability. The sixteenth request was a park-category equality control. Each arm used five warm-up rounds and ten measured rounds, shuffling the 16 requests each round with Python seed `1824 + zero_based_round`. Timing covered the request through the last byte of the body. All 960 responses, including warm-up, passed an independent fixture check for ordered IDs and returned count. All spatial results also passed coordinate bounds checks. For each request, the complete canonical JSON digest matched across all four arms after omitting the dynamic `timeStamp`. [Request parameters, response digests and individual timings](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

| Request | Samples per mode | Automatic median ms | Custom median ms | Change |
| --- | ---: | ---: | ---: | ---: |
| 0.1° viewport | 100 | 3.38 | 3.48 | 3% higher |
| 5° viewport | 100 | 13.81 | 5.13 | 63% lower |
| 30° viewport | 100 | 18.79 | 5.08 | 73% lower |
| Category = park | 20 | 5.13 | 5.40 | 5% higher |

The small-window and equality differences were within the variation between repeats. The broad-window gain appeared in both pairs. These latencies describe warm first pages on the fixture. Deep paging, different spatial distributions and geometry types can change which plan wins.

## Mixed traffic on one replica

The stock k6 concurrency workload ran in a separate container limited to one CPU and 512 MiB. Each arm started with five clients for five seconds, then ten clients for 20 seconds. The table uses only the ten-client scenario. The rate is its request count divided by the scheduled 20 seconds. Each p95 is calculated within that arm. [Per-workload counts, rates, latencies and errors](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

| Arm in execution order | Mixed requests/s | Mixed p95 ms | Viewport p95 ms |
| --- | ---: | ---: | ---: |
| Automatic 1 | 125.1 | 181.6 | 194.5 |
| Custom 1 | 280.5 | 62.5 | 63.6 |
| Custom 2 | 262.3 | 72.0 | 71.8 |
| Automatic 2 | 145.0 | 115.9 | 176.3 |

The two custom runs averaged 271 requests/s versus 135 with automatic planning. All 16,255 measured requests passed the workload checks without HTTP failures. The role setting affected every query, so this measures the potential gain from the change in plan mode. The proposed Honua change needs its own end-to-end measurement.

## Application CPU and replica count

How much capacity does a second replica buy with the same database? The same ten-client workload ran through an nginx round-robin proxy for every configuration. Each CPU budget used the sequence one replica, two, two, one. Honua had 1 GiB of memory across replicas in all eight runs. One replica had a six-query admission limit and a maximum pool size of six. Each of two replicas had three for both settings. PostgreSQL kept one CPU, 1 GiB and a warm dataset throughout. All runs used custom planning. [Per-replica routing counts and per-workload timings](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

| Total Honua CPUs | Honua replicas | MiB per replica | Requests/s, repeats 1 / 2 | Mixed p95 ms, repeats 1 / 2 |
| ---: | --- | ---: | ---: | ---: |
| 1 | 1 × 1 CPU | 1,024 | 289.7 / 291.7 | 78.5 / 69.6 |
| 1 | 2 × 0.5 CPU | 512 | 243.2 / 247.7 | 90.6 / 88.3 |
| 2 | 1 × 2 CPUs | 1,024 | 322.4 / 292.1 | 73.8 / 70.9 |
| 2 | 2 × 1 CPU | 512 | 330.2 / 317.6 | 70.3 / 71.4 |

At one total application CPU, splitting the budget across two replicas reduced mean throughput by 16%. At two total CPUs, two replicas averaged 324 requests/s and one averaged 307. Their throughput ranges overlapped, and the mixed p95 was 70–74 ms across all four runs. All 46,688 measured requests passed the workload checks. The two backends received equal traffic to within one request in each two-replica run, including warm-up.

These short, closed-loop measurements on one shared host favor keeping at least one CPU per replica for this workload. They leave the number of replicas needed on dedicated hardware open. For a production sizing decision, repeat on dedicated hosts at a fixed offered request rate and increase that rate until a per-workload p95 target is missed. Record completed and dropped requests, 503s, connection-acquisition wait, application and database CPU, and container CPU throttling. Hold aggregate database admission fixed across replica counts, then vary it independently to locate the next limit.

## Where to make the server change

In the inspected Honua trunk (`50f4db3`), the point reader already sends a transaction-local planner setting and the feature read in a single Npgsql batch. For a first page of 100 source-backed points using only a bounding box and default ID ordering, add a second expression to the settings command. This uses the same database round trip. [Planner eligibility and batch construction](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.Planner.cs#L28-L96) · [Raw point read site](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.RawPoint.cs#L52-L58)

```sql
SELECT set_config('max_parallel_workers_per_gather', '0', true),
       set_config('plan_cache_mode', 'force_custom_plan', true)
```

Use a narrower condition for the second expression. The current serial-read rule also covers offsets and page sizes up to 1,000, and the helper has multiple callers. Retain the existing ambient- and explicit-transaction checks. A prepared-statement replay on one PostgreSQL connection confirmed the scope. The same 30° request hit 3,031 buffers before the transaction, 29 with the two local settings inside it, and 3,031 after commit. The connection's plan mode returned to `auto`. [Plans before, inside and after the transaction](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

Validate the patched server against its own base image with the release workload at 1, 10, 50 and 100 clients. Compare per-class throughput, p95 and p99 over at least three measured runs. Include empty and sparse viewports, data with spatially clustered IDs, a second page, mixed attribute/spatial predicates, exact-count requests and a cancellation followed by pool reuse. Check returned feature IDs, ordering, count semantics and next links. These cases cover where replanning overhead or an ordered index scan could cost more than it saves.

## Reproducing the measurements

Use GeoBench `99e5d4b`, the image digests in the evidence file and a private Compose project. Generate the fixture with `python3 data/small/generate.py`, load it into the Honua PostGIS instance, and publish it with `adapters/honua/setup.sh`. Use the repository's baseline Honua configuration and the resource limits specified for each experiment. [Dataset generator](../data/small/generate.py) · [Honua setup](../adapters/honua/setup.sh)

- For the single-client replay, request `/ogc/features/collections/1/items?f=json&limit=100` with gzip negotiated. Append each recorded bbox or the park CQL2-text filter. Use the widths and city order listed in the evidence file, append the equality control, then shuffle for each round. Compare returned IDs to the first 100 matching fixture rows in ID order.
- For the planner comparison, set the test role's database-specific `plan_cache_mode` to the value for that arm and restart only Honua. Leave PostgreSQL running between arms. For k6, run `src/tests/concurrent.js` with `SERVER=honua CONCURRENT_LEVELS=10 CONCURRENT_WARMUP=5s CONCURRENT_DURATION=20s`.
- For the plans, enable `auto_explain` on fresh connections with analysis and buffer logging, a zero duration threshold and per-node timing disabled. Cycle through the three New York requests 12 times, then record a fresh plan for each size. Run timings with diagnostic logging disabled. For the same-connection check, prepare the recorded SQL, execute it 36 times cycling through the three sizes, then explain the large request before, inside and after the local-settings transaction.
- For replica comparisons, keep PostgreSQL and k6 at their stated quotas. Set the pool minimum to two on the single replica or one per replica with two. Restart all Honua replicas for each arm, wait for healthy status, and route k6 through a fresh one-worker nginx proxy with HTTP/1.1 upstream keepalive (32 connections), 0.5 CPU and 64 MiB. Verify upstream request counts from its access log.
