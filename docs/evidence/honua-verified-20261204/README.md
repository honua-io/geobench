# Honua performance verification

This campaign evaluates five Honua Server changes against revision `50f4db394a` and tests how the existing server scales with admission and replica count. It covers source-backed point queries, dense vector tiles, transactional edits and fixed database admission. The earlier investigations identified candidate optimizations using a released image and database probes. [Viewport investigation](../honua-feature-scaling-20261204.md) · [Output and write-path investigation](../honua-output-20261204/README.md)

## Feature HTTP comparison

| Arm | Honua source revision | Difference from baseline |
| --- | --- | --- |
| Baseline | [50f4db394a](https://github.com/honua-io/honua-server/commit/50f4db394ada0525e179295a8ed4205fe253805c) | Unmodified server |
| Planner | [fd36da752a](https://github.com/honua-io/honua-server/commit/fd36da752a6016a1a3b2d235d41cc77157d2ae71) | PostgreSQL custom planning for eligible, default-ordered first pages of 100 source points in a simple viewport |
| Combined | [a1b94023db](https://github.com/honua-io/honua-server/commit/a1b94023db1d2ef744de2260f92df6de40d5d36f) | Planner plus canonical JSONB property projection, direct XY output for eligible attribute pages, elimination of redundant Point tile passes and batched outbox writes |
| Configurable | [6ec1d2d83f](https://github.com/honua-io/honua-server/commit/6ec1d2d83f3c0b45c46d6c8dd5cd6d4ac6e8de29) | Combined optimizations with scoped custom planning disabled by default. The separate replay compares both settings on this binary. |

The Release builds used the same .NET 11 Linux x64 managed publishing configuration, PostGIS store and complete protocol profile. The private stack assigned one CPU and 1 GiB each to Honua and PostGIS, and one CPU and 512 MiB to k6. Each arm recreated Honua and its connection pools. All arms shared one warm PostgreSQL database, default automatic PostgreSQL planning, six query slots and a six-connection source pool. Exact HTTP response caching and adaptive admission were disabled. The application used ASP.NET Core and .NET 11.0.0 on Docker Engine 29.8.0 for Linux amd64 with Compose 5.5.1. These runs characterize the managed build and this dataset on a shared host.

The combined revision passed 323 targeted tests. The 237 PostgreSQL tests covered encoded point formats, spatial counts and tile budgets. The 33 OGC tests covered geometry and raw GeoJSON responses. The 53 server tests covered bounded planning and the feature-change path, including outbox rollback and transaction visibility. The cancellation test interrupted an in-flight viewport read and verified the planner settings on the same pooled PostgreSQL backend after reuse. The tile-budget, tile-reader and outbox repository files exercised in the component and HTTP probes have identical Git blobs in the combined revision. [Cancellation and pool reuse](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/tests/dotnet/Honua.Server.Tests/Features/FeatureStore/PostgresBoundedSpatialPlannerIntegrationTests.cs#L318-L369) · [Outbox integration tests](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/tests/dotnet/Honua.Server.Tests/Realtime/FeatureChangePrefixDriverTests.cs#L209-L284)

The planner arm gives the custom-planned viewport query its own prepared statement text. In a 24-query alternating history, an automatic 50-row page switched to a generic plan on its third execution when it shared history with the 100-row page. Isolating the statements delayed that switch until its sixth execution, matching the 50-row-only control. For the 30° viewport on that third execution, the shared plan touched 3,031 blocks and the isolated plan touched 15. [Prepared-plan replay](prepared-page-history.md)

The mixed track exercised the GeoBench viewport, equality, range and prefix filters at 1, 10, 50 and 100 closed-loop clients. Each level ran for 20 seconds after a separate 10-second warmup for the invocation. Three runs per arm rotated through baseline, combined and planner. Equality, range and prefix also ran separately on baseline and combined with five clients, five seconds of warmup and 12 seconds of measurement. Per-class throughput uses tagged completions divided by the nominal measurement interval. In-flight requests can finish as the next cohort starts. For example, k6 recorded up to 147 simultaneous virtual users in the first baseline invocation. The client counts identify the tagged cohort within the ramp. Container CPU per response includes warmup and the drain. [Mixed workload](../../../src/tests/concurrent.js)

The workload sends about 40% viewport requests, 30% category equalities, 20% temperature ranges and 10% feature-name prefixes. With the default count policy, the eligible viewport calls exercise scoped planning and JSONB record projection. The three attribute queries exercise the direct paged XY writer. These paths share database connections and the admission gate in the mixed run. [OGC query path selection](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.cs#L331-L412) · [Viewport reader](https://github.com/honua-io/honua-server/blob/a1b94023db1d2ef744de2260f92df6de40d5d36f/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.RawPoint.cs#L53-L137)

For correctness, a Python oracle reads the original 100,000 features from the seed-42 fixture. It independently calculates ordered IDs, coordinates, selected properties, counts and next pages for 15 viewport/city combinations, an empty viewport, attribute filters, an offset page and a combined spatial/attribute query. It follows next links and verifies their ordered IDs, coordinates, three fixture properties, counts and pagination. For each named request it also verifies HTTP 304 with that request’s ETag. The cross-build checks compare complete parsed response fingerprints for the 21 named requests, including the explicit offset page, after removing the request timestamp. Fingerprints include absolute links and depend on the public URL. The index-order sensitivity check reassigns feature IDs in longitude/latitude order in the campaign database. Both layouts exercise the default count policy and exact counts. Oracle timings include transfer, decompression and JSON parsing. The k6 checks allow empty result sets. The independent oracle verifies the expected features for its 21 cases. [Page oracle](verify-pages.py) · [Fixture generator](../../../data/small/generate.py)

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

With custom planning as the only change, all four request classes lost throughput and had higher p95 in each matched round at both 10 and 50 clients. At 100 clients, the same direction held in two of three rounds. The combined build had no client level with a throughput gain across all three rounds. At 50 clients its median throughput fell 13% even though two paired rounds improved. The three-round ranges overlap. [Per-class throughput, p50, p95 and p99](k6.csv) · [CPU by run](cpu.csv)

### Attribute filters in isolation

| Filter | Baseline → combined requests/s | Baseline → combined p95 ms | Baseline → combined DB CPU ms/response |
| --- | ---: | ---: | ---: |
| Equality | 100.3 → 124.8 | 82.7 → 85.1 | 3.21 → 3.70 |
| Range | 126.0 → 133.4 | 78.9 → 80.8 | 3.23 → 3.82 |
| Prefix | 143.2 → 128.1 | 72.7 → 86.8 | 4.54 → 5.47 |

Equality throughput improved in all three pairs. Prefix throughput fell and prefix p95 rose in every pair. Range p95 also rose in all three. The median DB CPU per response increased for all three filters, with mixed directions across paired runs. The point-writer microbenchmark below isolates the reduction in encoding time and allocation. These endpoint measurements include database reads, admission and transport. [Isolated runs](k6.csv) · [Container CPU measurements](cpu.csv)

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

Empty viewport medians were 8.3/11.7/9.8 ms (baseline/planner/combined) on original IDs and 8.1/9.5/9.6 ms on geographic IDs. The second page took 24.7/29.8/25.7 and 23.3/22.6/22.1 ms respectively. For exact counts, we ran one baseline/combined pair per layout. The 30° city medians were 49.1/40.6 ms with original IDs and 52.1/43.1 ms with geographic IDs. These single pairs serve as correctness controls. [All timings, match counts and validators](pages.csv)

Across the mixed and isolated tracks, k6 recorded 70,842 successful measured responses. The independent oracle verified 2,310 named page responses over 22 arm/layout/count combinations, followed eligible next links, and received 304 for all 462 conditional requests. Each named page had the same parsed response fingerprint and ETag across all arms and rounds for its layout and count policy. [Full-page fingerprints](page-fingerprints.json)

## Point properties and paged GeoJSON

On a fixed 101-row page with eleven published fields, encoding an aliased record as JSONB preserved the property text byte for byte and reduced median PostgreSQL execution time from 0.770 to 0.674 ms. All 30 alternating pairs improved. For a separate 100-point page with five attributes, the direct GeoJSON writer reduced median encoding time from 3.09 to 0.95 ms and calling-thread allocations from 410,144 to 55,152 bytes. All 24 pairs improved. The SQL probe measures database execution and result serialization. The writer probe starts with features already in memory. [Reproduction scripts and paired measurements](../honua-point-writers-20261204/README.md)

## Admission, replicas and prefix filters

The scaling experiment used release `786dc6e` with custom planning set on the database role. The source pool size and admission limit changed together. All six combinations of one or two application replicas and four, six or eight total query slots completed the 60 requests/s workload. At 320/s, 33–54% of scheduled requests completed. k6 ran out of available clients before dispatching the remainder. A second replica sharing the same total resource budget did not give a repeatable throughput gain. The rare prefix already used the fixture's name index. These results support keeping the admission defaults and existing prefix index for this workload. [Matched arrival-rate and prefix experiments](../honua-admission-20261204/README.md)

At 160 scheduled requests/s and eight source slots, doubling the PostgreSQL CPU quota reduced throttled scheduling periods from 82–84% to 3%. In the four successive arms (1, 2, 2, 1 database CPUs), the median sampled gate-wait moving average was 139, 1.5, 70 and 106 ms respectively, using snapshots with in-flight queries. These samples describe wait to enter the Honua concurrency gate. The server exposes this moving average separately from time spent checking a connection out of the Npgsql pool. The two higher-CPU arms had endpoint p95s of 227 and 701 ms, so this experiment supports a database throttling improvement without establishing a repeatable tail-latency gain. [Gate samples and container CPU counters](../honua-admission-20261204/runs.json)

## Dense tiles and transactional edits

For 30,000 Points that still exceeded the byte budget after optional properties were stripped, the five additional encoder passes produced identical bytes. Skipping them reduced median database encoding time from 1,990 to 415 ms across six paired runs. The shortcut applies only when PostGIS enforces a Point typmod. A mixed or unconstrained geometry column retains the simplification passes. [Tile fixture and results](../honua-tiles-outbox-20261204/README.md)

The OGC tile endpoint returned byte-identical successful tiles on the baseline (`50f4db394a`) and the earlier integrated candidate (`0accc85aeb`). Both refused the oversized 30,000-Point tile with HTTP 413. In one uncached request on each build, after other requests to the same stack, refusal time fell from 78.37 to 3.71 seconds. The line control simplified 320,000 vertices to 2,000 and returned all 1,000 features under the default budget. [Endpoint results and geometry checks](../honua-tiles-outbox-20261204/README.md)

With two concurrent database readers, batching the outbox INSERT and change-log UPDATE reduced writer transaction p95 from 4.061 to 3.682 ms. Committed edits rose from 370.55 to 439.38/s, while reader p95 rose from 2.330 to 2.613 ms. The test verified every committed edit's event and change row. The figures characterize a single writer on tmpfs. [Concurrent transaction results](../honua-tiles-outbox-20261204/commit-readers.json)

## Reproduce the feature comparison

Create a separate Honua Server checkout for each revision in the table. The campaign published each checkout with the same command on the Honua build host.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -m:4 -o artifacts/perf-managed
```

The [HTTP reproduction script](reproduce-http.sh) takes the baseline, planner and combined publish directories in table order, a Docker volume containing a compatible .NET runtime, an available loopback port and a new output directory. It seeds a private database, runs each arm, exports the raw results and checks them before producing the summary tables. The campaign runtime came from `mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea`.

For the separate viewport-policy comparison, pass the same runtime volume and use a new output directory. Each build and setting starts with fresh Honua connection pools. The script records the container environment to confirm the custom setting was absent in default runs and enabled in forced runs.

```bash
bash docs/evidence/honua-verified-20261204/reproduce-http.sh --viewport-policy \
  "$BASE_PUBLISH" "$CONFIGURABLE_PUBLISH" "$RUNTIME_VOLUME" "$HTTP_PORT" "$OUTPUT_DIR"
```

To identify the mounted Release binaries, the SHA-256 digests below come from the HTTP campaign publish directories.

| Build | Honua.Server.dll | Honua.Postgres.dll |
| --- | --- | --- |
| Baseline | `1d265d011c97ba20070755af6774fd4ddcb342ff09ca72c402e74f9fc4c8abfa` | `383fc7f01e788cc289b1e8d668a343bbfcb369c4cfb3f8d7a42a558fdade05a7` |
| Planner | `d3299c6ea2b74ca2708e276937949a65f37c75f9b7df0315c58519311969b60e` | `da6ba8f4acfc9fe7a92a5cb6f7f2a5d637272994ec88fbd3b476d07581c0beb5` |
| Combined | `2b68b8f51e15a084affbf1fa00bcd9675893dd2530f67af626263017fc10589d` | `c604792cf70d396292259ca06af7e1a6efc76f808e9d308acadf57635771bb34` |
