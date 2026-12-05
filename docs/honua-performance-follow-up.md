# Honua performance follow-up

These experiments follow the [verified Honua changes](honua-performance.md). The tile and viewport comparisons use SQL against one PostgreSQL instance on a shared host. The metadata trace measures warm public OGC Features requests. The raw GeoJSON experiment measures both collection writers and checks the public endpoint separately. [SQL and metadata measurements](https://github.com/honua-io/geobench/pull/60#issuecomment-7444243427)

In the SQL experiments, reusing geometry saved the most time when a dense vector tile needed several encoding attempts. For broad point viewports, the existing planner switch is the first option to test against deployment traffic. Combining two field-mask reads is worth testing where a round trip to PostgreSQL is expensive.

## Vector tiles that exceed their byte budget

Honua retries an oversized vector tile with fewer attributes and then progressively simplifies the geometry until the tile fits. Each retry can repeat the same feature selection, projection and clipping. We tested sharing that work across passes starting with the initial full tile, the attribute-stripped tile after the first overflow, or the first geometry simplification after both earlier passes overflow. [Tile experiment and payload checks](../scripts/honua-performance/follow-up/tiles/README.md)

On a 512,000-byte budget, the dense fixtures both fit at the second geometry simplification. Each returned all 1,000 features in ID order. The final line tile was 24,771 bytes and the polygon tile was 29,771 bytes. The shared and current encoders produced identical payloads at all seven budget passes.

Delaying reuse until the first geometry simplification kept the existing SQL for tiles that fit either early pass. It reduced dense-tile SQL time in all six pairs for each geometry type.

| Dense tile | Current median | Reuse from first simplification | Median paired reduction |
| --- | ---: | ---: | ---: |
| 1,000 lines | 4.48 s | 3.12 s | 26.5% |
| 1,000 polygons | 22.55 s | 16.95 s | 24.0% |

Starting reuse with the full pass cut dense-polygon SQL time by 49.4% and dense-line time by 25.5% in a separate comparison. It also cut time by 48.5% and 40.8% respectively on tiles that fit after stripping attributes. The cost showed up on 1,000-feature tiles that fit on the first pass, where it slowed polygons by 6.3% and lines by 7.0%. The two experiments had different absolute baselines, so each percentage compares arms from the same run.

Reuse also increased temporary I/O. At 4 MiB of PostgreSQL work memory, the polygon candidate that waited until the first simplification wrote 2,528 temporary 8 KiB blocks (19.75 MiB). The current path wrote none. These runs used memory-backed temporary storage. [Per-scenario timings and plan I/O](../scripts/honua-performance/follow-up/tiles/README.md#results)

To estimate the effect on a deployment, sample successful uncached requests by layer, geometry type and number of passes needed, alongside cache hits and final refusals. Honua logs a refusal when it exhausts the budget retries. That count misses expensive tiles that eventually fit. Replay the observed mix over HTTP with concurrent readers, recording p95, throughput and temporary I/O on the deployment's storage. Check tile bytes and statuses for first-pass fits, empty tiles and final refusals. Include concurrent edits because sharing work also changes which passes see the same database snapshot. [Tile response and refusal handling](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Hosting/Features/Rendering/VectorTileExecution.cs#L141-L204)

## Viewports and feature ID order

One candidate reads at most the first 2,048 rows in feature ID order. If they include 101 viewport matches, they supply the entire 100-feature page and its lookahead. Otherwise, the same SQL statement executes the spatial query over the full table and returns its ordered page. Both branches use the same database snapshot. The experiment covers first pages with the default numeric ID ordering and a simple bounding box.

We replayed request indices 0 through 9,999 from GeoBench's mixed-workload generator and counted matches in the first 2,048 IDs for each of its 4,000 shifted boxes. The same points were numbered in seed order and in longitude, latitude and original ID order. This measures how often the prefix can supply the page. The SQL replay below measures the cost of taking each path. [Workload generator](../scripts/honua-performance/admission/arrivals.js) · [Coverage calculation](../scripts/honua-performance/follow-up/viewport/coverage.py)

| Viewport width | Requests | Seed IDs supplied page | Geographic IDs supplied page |
| --- | ---: | ---: | ---: |
| Up to 2° | 601 | 0 | 0 |
| Over 2° through 5° | 1,166 | 251 | 0 |
| Over 5° | 2,233 | 1,811 | 0 |
| All widths | 4,000 | 2,062 (51.6%) | 0 |

With PostgreSQL's default automatic planning, the bounded probe cut SQL execution time by 85–92% at five city centers on the original fixture's 5° and 30° windows. It increased execution time on both widths with geographic IDs, and on narrow and empty queries with either layout. The 30° windows are diagnostic cases outside the mixed workload's 0.5°–10.5° range. The 4,000-box replay above measured prefix coverage only. [Paired SQL experiment and controls](../scripts/honua-performance/follow-up/viewport/README.md)

| ID layout | Viewport | Current median | Bounded median | Median paired change |
| --- | --- | ---: | ---: | ---: |
| Seed | 0.1° | 0.137 ms | 1.258 ms | +1.105 ms |
| Seed | 5° | 10.348 ms | 1.543 ms | −8.842 ms |
| Seed | 30° | 14.696 ms | 1.261 ms | −13.374 ms |
| Geographic | 0.1° | 0.137 ms | 1.476 ms | +1.305 ms |
| Geographic | 5° | 9.604 ms | 11.022 ms | +1.774 ms |
| Geographic | 30° | 14.643 ms | 17.478 ms | +2.444 ms |

Each row covers 45 paired observations across five cities. Execution time includes output serialization and excludes planning. All 192 page checks matched the expected ordered rows for their layout and viewport, including the extra row used for pagination. Rewriting the IDs also grew the table and indexes from 38 MB to 115 MB, so comparisons between layouts include a storage difference. Each pair within a layout used the same physical table. A bounding-box width threshold alone would send the geographic layout down the slower path.

For deployments that frequently serve broad point viewports, replay the same HTTP traffic with `Database__ForceCustomPlanForPointViewports` off and on. This existing deployment setting applies to eligible unfiltered, default-ordered first pages of 100 points when bounded serial reads are enabled. On the seed layout, the current SQL with a custom plan reached 1.105 ms at 5° and 0.934 ms at 30°. A new query strategy would need to beat that alternative and account for the cost of identifying suitable layers. [Configuration and eligibility](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/docs/reference/configuration/data-sources/postgis.md#bounded-source-backed-spatial-reads) · [Earlier HTTP results](honua-performance.md#final-default-and-opt-in-replay)

A separate forced-custom replay on the seed layout isolated PostgreSQL's just-in-time compilation (JIT). At 5°, compilation took 38.3 ms of the bounded probe's 41.3 ms. Switching JIT off reduced that probe to 3.04 ms, while the current query took 2.53 ms with JIT off. The same ordering held at 30° (2.47 and 2.13 ms). Each cell had 35 observations. This replay enabled per-node timing, so compare the arms within it. [JIT control and settings](../scripts/honua-performance/follow-up/viewport/README.md)

## Metadata on warm feature requests

A private Honua instance served 98 verified 100-feature pages for each of three public OGC Features queries. Each page incurred one connection-registry read, one row-policy read and three field-mask reads alongside its feature query. Two of the field-mask reads fetched the full set for the same scope. One provider call already batches a field-mask and a row-policy query. The configuration-generation reader also ran three times in a three-second idle control. [HTTP trace and reproduction](../scripts/honua-performance/follow-up/metadata/README.md)

| Query | Median HTTP | Policy and registry SQL per page | Feature SQL per page |
| --- | ---: | ---: | ---: |
| Category equality | 18.0 ms | 0.225 ms | 2.142 ms |
| Name prefix | 16.7 ms | 0.117 ms | 1.623 ms |
| 5° viewport | 31.9 ms | 0.110 ms | 20.064 ms |

SQL times are mean planning plus execution time inside PostgreSQL. They exclude pool waits, network round trips and client processing. HTTP medians use the 96 requests per shape that reused a connection. The trace used an anonymous caller, an empty policy set and a managed server build.

The next experiment would combine the two field-mask reads during request validation. PostgreSQL can return the masks in scope with a Boolean indicating which ones match the caller. Validation would apply the existing fallback rules to those rows and keep the fresh policy check immediately before feature execution. This could save one database round trip per page. A paired HTTP replay should cover active policies, a populated mask catalog and representative database latency, and verify identical access decisions before comparing timings.

## Repeated property names in raw GeoJSON

Honua's raw OGC collection writers decoded every attribute name on every row. The candidate remembers the first eligible UTF-8 name at each position for the duration of a page. A byte match reuses the decoded name while the normal lookup handles reordered keys, escapes and case-insensitive duplicates. Pages with at most two features skip this work.

On regular 100-feature pages with ten attributes, both writers saved 44,584 allocated bytes per page, a 45.2% reduction for the XY point writer and 40.6% for the raw geometry writer. Pages with reordered, missing and duplicate keys saved 23,504 bytes (23.6% and 21.3%). Both independent runs reproduced those savings. On regular pages, median paired encoding time fell 4.6–9.1% for raw geometry. For XY points, the first run took 2.1% longer and the second took 8.5% less time. These timings cover collection encoding with rows already in memory. [Measurements, controls and reproduction](../scripts/honua-performance/point-writers/raw-properties/README.md)

## Reproduce the coverage calculation

Run from the GeoBench root. The k6 replay imports the mixed workload's request generator and writes its boxes without making HTTP requests. The fixture must contain the standard 100,000 points.

```bash
python3 data/small/generate.py
mkdir -p artifacts/follow-up
docker run --rm --network none --cpus 1 --memory 256m -v "$PWD:/benchmark:ro" \
  grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755 \
  run --quiet /benchmark/scripts/honua-performance/follow-up/viewport/arrival-boxes.js \
  > artifacts/follow-up/boxes.json
python3 scripts/honua-performance/follow-up/viewport/coverage.py \
  data/small/init.sql artifacts/follow-up/boxes.json
```
