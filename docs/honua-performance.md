# Honua performance verification

This campaign evaluates five Honua Server changes against revision `50f4db394a` and tests how the existing server scales with admission and replica count. It covers source-backed point queries, dense vector tiles, transactional edits and fixed database admission. The earlier investigations identified candidate optimizations using a released image and database probes. [Viewport investigation](honua-viewport-planning.md) · [Output and write-path investigation](../scripts/honua-performance/output/README.md)

A follow-up measures the remaining opportunities in dense line and polygon tiles, viewport planning and repeat policy reads. [Follow-up experiments](honua-performance-follow-up.md)

## What to use

- On the final candidate with default settings, median mixed throughput rose 31% at 10 clients and 29% at 100. Throughput increased and p95 fell in all three paired rounds at each level. These figures apply to the original 100,000-point fixture and the managed server build. [Final HTTP replay](#final-default-and-opt-in-replay)
- The dense Point tile shortcut produced the largest measured reduction. On the 30,000-Point fixture it cut database encoding time by 79% and preserved the same HTTP 413. Successful tiles stayed byte-identical. The shortcut requires a database-enforced Point column.
- PostgreSQL spent 13% less time building point properties. The .NET writer allocated 72% fewer bytes per 100-feature page for equality, range and prefix on the full eleven-field fixture. Isolated equality throughput rose in all three initial HTTP pairs. Prefix throughput and tail latency regressed in that experiment and improved in the final replay. The two experiments give no consistent prefix result.
- Outbox batching increased committed edits per second by 19% and reduced writer p95 by 9% in the one-writer, two-reader test. Reader p95 increased by 12%.
- Keep PostgreSQL's automatic planner as the default. A custom plan helped larger viewports on the original feature-ID layout, and the benefit changed with ID ordering and traffic mix. The server exposes a scoped opt-in for workloads that reproduce the gain. [Setting and eligibility](https://github.com/honua-io/honua-server/blob/6ec1d2d83f3c0b45c46d6c8dd5cd6d4ac6e8de29/docs/reference/configuration/data-sources/postgis.md#bounded-source-backed-spatial-reads)
- Keep the existing prefix index and size database admission and replicas against the local workload. The replica comparison under a fixed resource budget produced no repeatable throughput gain. Doubling database CPU consistently reduced PostgreSQL throttling. Production capacity at a given p95 target still needs a dedicated-host run with an arrival generator that can sustain the target rate.

## Feature HTTP comparison

| Arm | Honua source revision | Difference from baseline |
| --- | --- | --- |
| Baseline | [50f4db394a](https://github.com/honua-io/honua-server/commit/50f4db394ada0525e179295a8ed4205fe253805c) | Unmodified server |
| Planner | [fd36da752a](https://github.com/honua-io/honua-server/commit/fd36da752a6016a1a3b2d235d41cc77157d2ae71) | PostgreSQL custom planning for eligible, default-ordered first pages of 100 source points in a simple viewport |
| Combined | [a1b94023db](https://github.com/honua-io/honua-server/commit/a1b94023db1d2ef744de2260f92df6de40d5d36f) | Planner plus canonical JSONB property projection, direct XY output for eligible attribute pages, elimination of redundant Point tile passes and batched outbox writes |
| Configurable | [6ec1d2d83f](https://github.com/honua-io/honua-server/commit/6ec1d2d83f3c0b45c46d6c8dd5cd6d4ac6e8de29) | Combined optimizations with scoped custom planning disabled by default. The separate replay compares both settings on this binary. [Final branch tip with additional tests](https://github.com/honua-io/honua-server/commit/114f9ba144751fda3850e2486d9e8d22432089d3) |

The Release builds used the same .NET 11 Linux x64 managed publishing configuration, PostGIS store and complete protocol profile. The private stack assigned one CPU and 1 GiB each to Honua and PostGIS, and one CPU and 512 MiB to k6. Each arm recreated Honua and its connection pools. All arms shared one warm PostgreSQL database, default automatic PostgreSQL planning, six query slots and a six-connection source pool. Exact HTTP response caching and adaptive admission were disabled. The application used ASP.NET Core and .NET 11.0.0 on Docker Engine 29.8.0 for Linux amd64 with Compose 5.5.1. The HTTP comparisons used PostgreSQL 17.5 and PostGIS 3.5.2. These runs characterize the managed build and this dataset on a shared host.

The combined revision passed 323 targeted tests. The 237 PostgreSQL tests covered encoded point formats, spatial counts and tile budgets. The 33 OGC tests covered geometry and raw GeoJSON responses. The 53 server tests covered bounded planning and the feature-change path, including outbox rollback and transaction visibility. The cancellation test interrupted an in-flight viewport read and verified the planner settings on the same pooled PostgreSQL backend after reuse. The tile-budget, tile-reader and outbox repository files exercised in the component and HTTP probes have identical Git blobs in the combined revision. [Cancellation and pool reuse](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/tests/dotnet/Honua.Server.Tests/Features/FeatureStore/PostgresBoundedSpatialPlannerIntegrationTests.cs#L318-L369) · [Outbox integration tests](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/tests/dotnet/Honua.Server.Tests/Realtime/FeatureChangePrefixDriverTests.cs#L209-L284)

The final configurable branch also passed 268 targeted integration tests with .NET SDK 11.0.100, with 212 PostgreSQL tests and 56 server tests. The tests cover the unset, explicitly disabled and enabled settings, prepared statement reuse and cancellation followed by pool reuse. Its test-only tip has the same production source tree as the configurable binary. [Final implementation and tests](https://github.com/honua-io/honua-server/commit/114f9ba144751fda3850e2486d9e8d22432089d3)

The planner arm gives the custom-planned viewport query its own prepared statement text. In a 24-query alternating history, an automatic 50-row page switched to a generic plan on its third execution when it shared history with the 100-row page. Isolating the statements delayed that switch until its sixth execution, matching the 50-row-only control. For the 30° viewport on that third execution, the shared plan touched 3,031 blocks and the isolated plan touched 15. [Prepared-plan replay](../scripts/honua-performance/http-read/prepared-page-history.md)

The mixed track exercised the GeoBench viewport, equality, range and prefix filters at 1, 10, 50 and 100 closed-loop clients. Each level ran for 20 seconds after a separate 10-second warmup for the invocation. Three runs per arm rotated through baseline, combined and planner. Equality, range and prefix also ran separately on baseline and combined with five clients, five seconds of warmup and 12 seconds of measurement. Per-class throughput uses tagged completions divided by the nominal measurement interval. In-flight requests can finish as the next cohort starts. For example, k6 recorded up to 147 simultaneous virtual users in the first baseline invocation. The client counts identify the tagged cohort within the ramp. Container CPU per response includes warmup and the drain. [Mixed workload](../src/tests/concurrent.js)

The workload sends about 40% viewport requests, 30% category equalities, 20% temperature ranges and 10% feature-name prefixes. With the `OmitWhenExpensive` count policy, a Honua-only diagnostic setting, the eligible viewport calls exercise scoped planning and JSONB record projection. The three attribute queries exercise the direct paged XY writer. These paths share database connections and the admission gate in the mixed run. [OGC query path selection](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.cs#L331-L412) · [Viewport reader](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.RawPoint.cs#L53-L137)

For correctness, a Python oracle reads the original 100,000 features from the seed-42 fixture. It independently calculates ordered IDs, coordinates, selected properties, counts and next pages for 15 viewport/city combinations, an empty viewport, attribute filters, an offset page and a combined spatial/attribute query. It follows next links and verifies their ordered IDs, coordinates, three fixture properties, counts and pagination. For each named request it also verifies HTTP 304 with that request’s ETag. The cross-build checks compare complete parsed response fingerprints for the 21 named requests, including the explicit offset page, after removing the request timestamp. Fingerprints include absolute links and depend on the public URL. The index-order sensitivity check reassigns feature IDs in longitude/latitude order in the campaign database. Both layouts exercise `OmitWhenExpensive` and `Exact` counts. Oracle timings include transfer, decompression and JSON parsing. The k6 checks allow empty result sets. The independent oracle verifies the expected features for its 21 cases. [Page oracle](../scripts/honua-performance/http-read/verify-pages.py) · [Fixture generator](../data/small/generate.py)

We compare the three per-run measurements for each arm. A repeatable directional change has the same sign in all three baseline/candidate pairs for that endpoint or workload. We report medians and run-level spread for mixed traffic. Tail latency and throughput are evaluated separately. The combined arm includes multiple changes, so a difference between baseline and combined alone cannot identify which change caused it.

### Mixed-load results

| Clients | Build | Requests/s, median (range) | p95 ms, median (range) | p99 ms, median |
| ---: | --- | ---: | ---: | ---: |
| 1 | Baseline | 48.5 (31.5–49.7) | 29.2 (28.3–60.4) | 41.1 |
| 1 | Planner | 40.4 (38.7–42.4) | 33.9 (32.2–42.4) | 68.8 |
| 1 | Combined | 60.4 (36.5–68.0) | 23.9 (19.1–55.3) | 37.6 |
| 10 | Baseline | 75.8 (70.4–82.5) | 213.4 (199.9–218.5) | 273.5 |
| 10 | Planner | 51.6 (44.8–53.2) | 310.1 (300.0–393.7) | 385.3 |
| 10 | Combined | 80.1 (56.0–110.5) | 199.6 (144.0–277.2) | 260.1 |
| 50 | Baseline | 76.0 (53.4–77.2) | 939.7 (898.0–1416.2) | 1076.6 |
| 50 | Planner | 48.0 (41.5–55.0) | 1520.3 (1291.1–1666.5) | 1694.8 |
| 50 | Combined | 65.8 (56.1–90.7) | 1090.9 (720.9–1276.7) | 1317.3 |
| 100 | Baseline | 67.8 (44.7–87.5) | 2105.0 (1488.3–3066.2) | 2491.1 |
| 100 | Planner | 47.2 (46.4–53.4) | 2761.1 (2427.6–2974.4) | 3261.9 |
| 100 | Combined | 62.0 (59.5–77.9) | 2205.1 (1796.9–2468.9) | 2316.5 |

With custom planning as the only change, all four request classes lost throughput and had higher p95 in each matched round at both 10 and 50 clients. At 100 clients, the same direction held in two of three rounds. The combined build had no client level with a throughput gain across all three rounds. At 50 clients its median throughput fell 13% even though two paired rounds improved. The three-round ranges overlap. [Per-class throughput, p50, p95 and p99](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/k6.csv) · [CPU by run](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/cpu.csv)

### Final default and opt-in replay

We compared the baseline with the final candidate on the original feature IDs. On the candidate, the scoped viewport setting was either absent (the shipping default) or explicitly enabled, verified from the running container in each arm. We rotated the three arms over three rounds. Each client level had its own k6 invocation, with five seconds of warmup and 20 seconds of measurement. This avoids overlap between the 10- and 100-client cohorts. The data, query mix, count policy, admission and CPU quotas matched the first comparison.

| Clients | Build / policy | Requests/s, median (range) | p95 ms, median (range) | p99 ms, median | DB CPU ms/response, median |
| ---: | --- | ---: | ---: | ---: | ---: |
| 10 | Baseline | 56.5 (43.4–76.8) | 283.6 (201.2–366.6) | 302.9 | 8.76 |
| 10 | Candidate, default | 74.2 (53.9–88.2) | 202.5 (186.9–293.8) | 286.6 | 8.88 |
| 10 | Candidate, custom | 120.8 (87.5–158.8) | 137.4 (101.5–195.0) | 194.2 | 3.95 |
| 100 | Baseline | 58.1 (39.7–70.5) | 2142.1 (1878.9–3467.6) | 2278.9 | 9.90 |
| 100 | Candidate, default | 74.8 (45.0–82.9) | 1649.5 (1502.7–2800.2) | 1742.5 | 8.89 |
| 100 | Candidate, custom | 130.3 (113.2–134.9) | 1000.6 (927.2–1141.7) | 1078.2 | 3.10 |

Default versus baseline, throughput increased and p95 fell in all three matched rounds for every request class at both levels. Application CPU per response also fell in each pair. On the same candidate binary, enabling custom planning further increased mixed throughput, lowered p95 and reduced database CPU per response in each pair. The first ramped comparison and the geographically reordered fixture gave different planner results. The data layout and the workload over which the pool accumulates prepared statements matter when choosing this setting. [Per-class results](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/viewport-policy/k6.csv) · [CPU and throttling](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/viewport-policy/cpu.csv)

We also repeated the five-client prefix track on baseline and default. Across three pairs, median throughput rose from 38.8 to 60.9 requests/s, p95 fell from 194.8 to 145.4 ms and p99 fell from 216.8 to 186.4 ms. All three pairs improved on each metric. The first experiment below showed the opposite throughput and p95 directions and a different baseline. Neither experiment isolates a prefix-specific code change.

The replay recorded 34,157 successful measured responses. All 945 named page responses matched across builds and settings on the original fixture, and all 189 conditional requests returned 304. Together with the first comparison, this gives 104,999 successful measured feature requests, 3,255 named page checks and 651 conditional checks. The oracle also followed eligible next links. [Per-case checks](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/viewport-policy/pages.csv) · [Complete response fingerprints](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/viewport-policy/page-fingerprints.json)

### Attribute filters in isolation

| Filter | Baseline → combined requests/s | Baseline → combined p95 ms | Baseline → combined DB CPU ms/response |
| --- | ---: | ---: | ---: |
| Equality | 100.3 → 124.8 | 82.7 → 85.1 | 3.21 → 3.70 |
| Range | 126.0 → 133.4 | 78.9 → 80.8 | 3.23 → 3.82 |
| Prefix | 143.2 → 128.1 | 72.7 → 86.8 | 4.54 → 5.47 |

Equality throughput improved in all three pairs. Prefix throughput fell and prefix p95 rose in every pair. Range p95 also rose in all three. The median DB CPU per response increased for all three filters, with mixed directions across paired runs. The point-writer microbenchmark below isolates the reduction in encoding time and allocation. These endpoint measurements include database reads, admission and transport. [Isolated runs](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/k6.csv) · [Container CPU measurements](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/cpu.csv)

Equality, range and prefix use the same paged writer. PostgreSQL applies the predicate before the writer receives the page. Even for 100 output features, the captured prefix plans did different amounts of work. One discarded 88 rows and another discarded 4,188. The initial HTTP regression alone does not establish that bypassing the writer for prefix or range would help. [Writer selection](https://github.com/honua-io/honua-server/blob/114f9ba144751fda3850e2486d9e8d22432089d3/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.cs#L376-L407) · [Prefix plans](../scripts/honua-performance/admission/README.md#what-postgresql-did-for-name-prefixes)

### Viewport size and feature ID order

The planner-only change sped up every 5° and 30° city comparison on the original feature IDs. When we reassigned IDs in geographic order, the same change helped only two of fifteen 5° comparisons and five of fifteen 30° comparisons. The table shows HTTP latency in milliseconds. Each cell takes the median of five requests per city, then the median across five cities, then across three rounds.

| Feature ID order | Viewport width | Baseline | Planner | Combined |
| --- | ---: | ---: | ---: | ---: |
| Original | 0.1° | 8.0 | 12.6 | 9.7 |
| Original | 5° | 23.4 | 19.0 | 12.8 |
| Original | 30° | 29.6 | 18.6 | 13.0 |
| Geographic | 0.1° | 8.6 | 10.2 | 10.0 |
| Geographic | 5° | 21.6 | 33.2 | 35.9 |
| Geographic | 30° | 29.0 | 30.5 | 33.9 |

Empty viewport medians were 8.3/11.7/9.8 ms (baseline/planner/combined) on original IDs and 8.1/9.5/9.6 ms on geographic IDs. The second page took 24.7/29.8/25.7 and 23.3/22.6/22.1 ms respectively. For exact counts, we ran one baseline/combined pair per layout. The 30° city medians were 49.1/40.6 ms with original IDs and 52.1/43.1 ms with geographic IDs. These single pairs serve as correctness controls. [All timings, match counts and validators](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/pages.csv)

Across the mixed and isolated tracks, k6 recorded 70,842 successful measured responses. The independent oracle verified 2,310 named page responses over 22 arm/layout/count combinations, followed eligible next links, and received 304 for all 462 conditional requests. Each named page had the same parsed response fingerprint and ETag across all arms and rounds for its layout and count policy. [Full-page fingerprints](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/page-fingerprints.json)

## Point properties and paged GeoJSON

On a fixed 101-row page with eleven published fields, encoding an aliased record as JSONB preserved the property text byte for byte and reduced median PostgreSQL execution time from 0.770 to 0.674 ms. All 30 alternating pairs improved. For a separate 100-point page with five attributes, the direct GeoJSON writer reduced median encoding time from 3.09 to 0.95 ms and calling-thread allocations from 410,144 to 55,152 bytes. All 24 pairs improved. The SQL probe measures database execution and result serialization. The writer probe starts with features already in memory. [Reproduction scripts and paired measurements](../scripts/honua-performance/point-writers/README.md)

We also replayed the first 100 matching features for equality, range and prefix with all eleven published properties. Each writer produced the same complete page fingerprint as the live endpoint for its filter. Allocation fell from 478,016–478,136 to 133,848 bytes per page in all 72 matched pairs. Median paired encoding time fell 62% for equality, 62% for range and 64% for prefix. These measurements exclude database reads and transport. [Per-filter samples, response fingerprints and reproduction](../scripts/honua-performance/point-writers/predicate-pages/README.md)

A separate HTTP fixture verified string public IDs (including Unicode and leading zeros), layer-wide field masking on anonymous reads, field aliases and projection, timestamps, nulls and a high-precision decimal. The baseline and combined server returned identical response bytes after normalizing the response timestamp for all four query shapes. All 16 conditional requests returned empty 304s. Both builds preserved every decimal digit and retained the existing endpoint-specific representation. The unprojected viewport emitted a quoted string and the paged path emitted a JSON number. [Edge fixture, response hashes and reproduction](../scripts/honua-performance/point-writers/README.md#matched-http-contract-probe)

## Admission, replicas and prefix filters

The scaling experiment used release `786dc6e` with custom planning set on the database role. The source pool size and admission limit changed together. All six combinations of one or two application replicas and four, six or eight total query slots completed the 60 requests/s workload. At 320/s, 33–54% of scheduled requests completed. k6 ran out of available clients before dispatching the remainder. A second replica sharing the same total resource budget did not give a repeatable throughput gain. The rare prefix already used the fixture's name index. These results support keeping the admission defaults and existing prefix index for this workload. [Matched arrival-rate and prefix experiments](../scripts/honua-performance/admission/README.md)

At 160 scheduled requests/s and eight source slots, doubling the PostgreSQL CPU quota reduced throttled scheduling periods from 82–84% to 3%. In the four successive arms (1, 2, 2, 1 database CPUs), the median sampled gate-wait moving average was 139, 1.5, 70 and 106 ms respectively, using snapshots with in-flight queries. These samples describe wait to enter the Honua concurrency gate. The server exposes this moving average separately from time spent checking a connection out of the Npgsql pool. The two higher-CPU arms had endpoint p95s of 227 and 701 ms, so this experiment supports a database throttling improvement without establishing a repeatable tail-latency gain. [Gate samples and container CPU counters](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-admission-20261204/runs.json)

In a separate experiment on the combined build, we held admission at four slots and measured waits inside the Npgsql driver. With a four-connection limit, 383 contended checkouts averaged 5.32 ms each. With eight connections, the driver recorded zero waits in all four windows. Honua's own queue still reached 75–77 waiters across the two settings. All 7,523 issued requests returned valid responses, and k6 dropped 15,521 scheduled arrivals before sending them. HTTP p95 varied between repetitions, so these results establish where requests waited and leave the end-to-end benefit of a larger pool unresolved. [Driver checkout measurements and positive control](../scripts/honua-performance/http-read/pool-wait/README.md)

## Dense tiles and transactional edits

For 30,000 Points that still exceeded the byte budget after optional properties were stripped, the five additional encoder passes produced identical bytes. Skipping them reduced median database encoding time from 1,990 to 415 ms across six paired runs. The shortcut applies only when PostGIS enforces a Point typmod. A mixed or unconstrained geometry column retains the simplification passes. [Tile fixture and results](../scripts/honua-performance/tiles-outbox/README.md)

The OGC tile endpoint returned byte-identical successful tiles on the baseline (`50f4db394a`) and the earlier integrated candidate (`0accc85aeb`). Both refused the oversized 30,000-Point tile with HTTP 413. In one uncached request on each build, after other requests to the same stack, refusal time fell from 78.37 to 3.71 seconds. The line control simplified 320,000 vertices to 2,000 and returned all 1,000 features under the default budget. [Endpoint results and geometry checks](../scripts/honua-performance/tiles-outbox/README.md)

With two concurrent database readers, batching the outbox INSERT and change-log UPDATE reduced writer transaction p95 from 4.061 to 3.682 ms. Committed edits rose from 370.55 to 439.38/s, while reader p95 rose from 2.330 to 2.613 ms. The test verified every committed edit's event and change row. The figures characterize a single writer on tmpfs. [Concurrent transaction results](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/commit-readers.json)

## Reproduce the feature comparison

The recorded run tables, plan details and response fingerprints are available from the [immutable measurement snapshot](https://github.com/honua-io/geobench/tree/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence). New runs write to the output directory supplied to each probe. Use a fresh location under the checkout's ignored `artifacts/` directory to keep the raw measurements locally.

Create a separate Honua Server checkout for each revision in the table. The campaign published each checkout with the same command on the Honua build host.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -m:4 -o artifacts/perf-managed
```

The [HTTP reproduction script](../scripts/honua-performance/http-read/reproduce-http.sh) takes the baseline, planner and combined publish directories in table order, a Docker volume containing a compatible .NET runtime, an available loopback port and a new output directory. It seeds a private database, runs each arm, exports the raw results and checks them before producing the summary tables. The campaign runtime came from `mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea`.

From the GeoBench checkout, create the shared runtime volume once. Set the publish-directory variables to the corresponding build outputs.

```bash
RUNTIME_VOLUME=$(docker volume create)
docker run --rm -v "$RUNTIME_VOLUME:/runtime" --entrypoint sh \
  mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea \
  -c 'cd /usr/share/dotnet && cp -a dotnet host shared /runtime/'
bash scripts/honua-performance/http-read/reproduce-http.sh \
  "$BASE_PUBLISH" "$PLANNER_PUBLISH" "$COMBINED_PUBLISH" \
  "$RUNTIME_VOLUME" "$HTTP_PORT" "$OUTPUT_DIR"
```

For the separate viewport-policy comparison, pass the same runtime volume and use a new output directory. Each build and setting starts with fresh Honua connection pools. The script records the container environment to confirm the custom setting was absent in default runs and enabled in forced runs.

```bash
bash scripts/honua-performance/http-read/reproduce-http.sh --viewport-policy \
  "$BASE_PUBLISH" "$CONFIGURABLE_PUBLISH" "$RUNTIME_VOLUME" "$HTTP_PORT" "$OUTPUT_DIR"
```

To identify the mounted Release binaries, the SHA-256 digests below come from the HTTP campaign publish directories.

| Build | Honua.Server.dll | Honua.Postgres.dll |
| --- | --- | --- |
| Baseline | `1d265d011c97ba20070755af6774fd4ddcb342ff09ca72c402e74f9fc4c8abfa` | `383fc7f01e788cc289b1e8d668a343bbfcb369c4cfb3f8d7a42a558fdade05a7` |
| Planner | `d3299c6ea2b74ca2708e276937949a65f37c75f9b7df0315c58519311969b60e` | `da6ba8f4acfc9fe7a92a5cb6f7f2a5d637272994ec88fbd3b476d07581c0beb5` |
| Combined | `2b68b8f51e15a084affbf1fa00bcd9675893dd2530f67af626263017fc10589d` | `c604792cf70d396292259ca06af7e1a6efc76f808e9d308acadf57635771bb34` |
| Configurable | `b1739b3fd2d87aaac5e160bcce9a43a9590fca3f3cae7c04584675a3f29adb8f` | `312f16127ce6658c272b68f922b64b379a63d54db47459c6f3b7f7e4e2596835` |
