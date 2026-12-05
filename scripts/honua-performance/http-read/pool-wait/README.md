# PostgreSQL driver-pool waits and Honua admission

Honua's database connection provider waits for a query admission slot before calling `OpenConnectionWithRetryAsync`. The monitoring endpoint exposes admission wait EWMA, queue length and current concurrency. Honua's default metrics exporter subscribes to its own connection-pool meter. Its Npgsql tracing registration does not subscribe to the driver's metrics. [Honua acquisition path](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/src/Honua.Db/Postgres.Shared/Features/Infrastructure/Caching/CachingDatabaseConnectionProvider.cs#L79-L121) · [Telemetry meter registration](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/src/Honua.ServiceDefaults/Extensions.cs#L33-L48)

Npgsql 10.0.1 emits a synchronous `db.client.connection.npgsql.pending_requests` increment once a checkout has exhausted both idle connections and immediate pool growth. It emits a decrement in a `finally` block after this wait path exits. The diagnostic installs a .NET startup hook that integrates the driver counter over monotonic elapsed time by pool. At a drained measurement boundary the area is the sum of durations spent in that path. It also records start and end counts, maximum concurrent waits, driver timeouts, physical opens, command starts and the reported pool limit. The hook uses numeric pool identifiers to keep connection strings out of the results. Its counters cannot give individual checkout percentiles or timings for immediate idle rents or physical connection setup. The instrumented wait includes driver wakeup and the retry path inside the measured region. [Npgsql pool acquisition](https://github.com/npgsql/npgsql/blob/v10.0.1/src/Npgsql/PoolingDataSource.cs#L124-L201) · [Npgsql driver metrics](https://github.com/npgsql/npgsql/blob/v10.0.1/src/Npgsql/MetricsReporter.cs) · [Listener](StartupHook.cs)

## Results

With Honua's query gate fixed at four, raising the Npgsql maximum from four to eight eliminated observed driver-pool waits in both repetitions at both arrival rates. At four connections per pool, 383 contended checkouts spent a combined 2,035.69 ms waiting, averaging 5.32 ms per contended checkout. In each process, two pool-name groups executed commands and reported the configured pool limit. One group accounted for every observed wait. The positive control registered a single 153.92 ms driver wait. [Per-pool measurements and gate samples](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/pool-wait/measurements.json)

| Pool max | Run | Arrivals/s | Valid responses | Dropped arrivals | HTTP p95 ms | Driver waits | Total driver wait ms | Peak sampled gate waiters | Peak gate EWMA ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 | 1 | 160 | 1,491 | 430 | 791 | 124 | 437.61 | 75 | 328 |
| 4 | 1 | 320 | 1,337 | 2,504 | 916 | 120 | 355.74 | 77 | 288 |
| 8 | 1 | 160 | 1,227 | 693 | 1,097 | 0 | 0 | 75 | 364 |
| 8 | 1 | 320 | 642 | 3,198 | 2,376 | 0 | 0 | 76 | 801 |
| 8 | 2 | 160 | 712 | 1,208 | 1,759 | 0 | 0 | 76 | 378 |
| 8 | 2 | 320 | 664 | 3,177 | 2,037 | 0 | 0 | 76 | 730 |
| 4 | 2 | 160 | 690 | 1,231 | 3,153 | 59 | 580.72 | 76 | 1,739 |
| 4 | 2 | 320 | 760 | 3,080 | 1,832 | 80 | 661.63 | 76 | 429 |

All 7,523 issued requests returned validated responses. All windows recorded zero 503s, other HTTP failures, driver timeouts and provider timeout or failure increments. The generator dropped 15,521 arrivals before issuing a request. Both pool settings reached 75 or more queued Honua admissions. The repeated 160/s run at pool size four varied from 1,491 to 690 valid responses. These short windows support distinguishing a driver checkout bottleneck from admission pressure. HTTP variability and dropped arrivals leave the throughput and latency benefit of increasing the default pool size unresolved.

## Protocol

The candidate at `a1b94023db1d2ef744de2260f92df6de40d5d36f` serves the 100,000 source-point fixture using one replica, a fixed gate of four and the omit-expensive-count policy. Honua and PostGIS each receive one CPU and 1 GiB. The generator has one CPU, 512 MiB and a cap of 80 VUs. The arms configure pool maxima of 4, 8, 8, 4. Every arm recreates Honua, warms for 5 s at 160 scheduled arrivals/s, then receives matched 12 s arrival windows at 160 and 320/s. All arms share the private database. Each new process starts with fresh pools. The mix consists of 40% viewport, 30% equality, 20% numeric range and 10% prefix reads. A separate process first holds a single-connection pool busy for 150 ms to verify that the hook can see actual driver contention. [Deterministic workload](../../admission/arrivals.js) · [Compose wrapper](run.sh)

The measured driver interval begins before the first gate poll and ends after k6 and its final drain. This includes background work and administrative gate polls. Honua admission is sampled approximately once per second while k6 runs, including driver launch and teardown. Each observed gate EWMA already combines prior admissions. Its maximum is a sampled maximum of that moving average. Near saturation, k6 can exhaust its 80 VUs and drop arrivals before creating an HTTP request. Counts of issued requests, valid responses, failures, 503s and generator drops are reported separately. The in-process listener synchronizes callbacks, including command starts. All four arms have the same listener. The main uninstrumented HTTP benchmarks supply the candidate performance comparisons.

The managed binaries used these SHA-256 digests.

| File | SHA-256 |
| --- | --- |
| Honua.Server.dll | `2b68b8f51e15a084affbf1fa00bcd9675893dd2530f67af626263017fc10589d` |
| Honua.Postgres.dll | `c604792cf70d396292259ca06af7e1a6efc76f808e9d308acadf57635771bb34` |
| Npgsql.dll | `2825fff12be535dfc83bbd2a7a8f10fb77e4dac168043746eb82a2dd787b00e0` |
| PoolWaitProbe.dll | `77acf26685962c4cc01a8d3b1a304ef94363cf608a62208220e61bbf4a35c378` |

## Reproduce

Use Bash, Docker Compose v2 with `!override` support, the .NET 11 SDK, Python 3.10+, curl, jq, an available loopback port and a new output directory. Supply a managed Honua publish and a Docker volume containing its compatible .NET runtime. See the [HTTP evidence](../../../../docs/honua-performance.md) for the publish command and pinned runtime image. On a shared build host, run the build and benchmark under the host's build semaphore. The private database, application and network are removed on exit. The output directory retains the fixture, phase markers, gate samples, binary digests, summaries and load-generator logs.

```bash
e=scripts/honua-performance/http-read/pool-wait
scratch=$(mktemp -d)
dotnet build "$e/PoolWaitProbe.csproj" -c Release \
  --artifacts-path "$scratch/build" -o "$scratch/listener"
bash "$e/run.sh" "$PUBLISH_DIR" "$RUNTIME_VOLUME" \
  "$scratch/listener" "$HTTP_PORT" "$scratch/out"
python3 "$e/summarize.py" "$scratch/out" > "$scratch/measurements.json"
```

The JSON records individual per-pool counters and gate samples per arm and rate. Each four-element gate observation gives UTC time, in-flight count, queued waiters and admission wait EWMA in milliseconds. The hook groups counters by the driver's pool-name tag, so data sources with the same name contribute to one group. The exported numeric IDs restart at each application process. A null driver limit means the listener observed commands for that tag without observing a positive maximum. The configured pool maximum applies per pool. `wait_ms` is summed across actual contended checkouts in the window. Divide by `wait_ends` to get their mean duration when the count is positive.
