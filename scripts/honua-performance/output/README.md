# Honua feature output, vector tiles and concurrency

Two PostGIS probes found avoidable work after the query planner has chosen which features to read. Generating point properties directly as JSON reduced median database execution time by 23–27% on one populated page. A dense point tile exceeded its byte budget and five successive simplifications produced identical bytes. The earlier viewport experiment measured HTTP latency and mixed throughput. These two follow-ups measure database behavior. [Viewport and replica measurements](../../../docs/honua-viewport-planning.md)

The implementation follow-up compares the scoped planner, feature output, dense tile and outbox changes against their common server baseline. [Implementation and verification results](../../../docs/honua-performance.md)

## Feature properties on typed source columns

For mapped columns in the captured raw-point query, Honua calls `jsonb_build_object` and casts the result to text. The .NET writer parses that text to select schema properties and assemble each GeoJSON feature. A small first change would use `row_to_json` over the authorized columns with their public field aliases. It can keep the current reader and writer contracts. [Captured query](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json) · [Point reader](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.RawPoint.cs#L80-L106) · [GeoJSON writer](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.CollectionETag.cs#L161-L194)

| Property expression | Run 1 median ms | Run 2 median ms | Run 3 median ms |
| --- | ---: | ---: | ---: |
| Current `jsonb_build_object(...)::text` | 1.446 | 1.146 | 1.082 |
| `json_build_object(...)::text` | 1.314 | 0.880 | 0.864 |
| `row_to_json(projected_record)::text` | 1.117 | 0.831 | 0.812 |

Each run used a fresh connection to the same warm database on a shared host. The three expressions used the same 5° New York bounds, ID ordering, 101 rows and 11 properties from the seed-42 GeoBench fixture. Each run discarded six warm-up rounds, then executed 36 rounds in balanced order. The probe checked all IDs, coordinates, public IDs and JSON property values across the three expressions. SQL timings include binary result conversion. The measured interval excludes planning, network transfer and .NET response generation. [Reproducible SQL](point-properties.sql) · [PostgreSQL EXPLAIN](https://www.postgresql.org/docs/17/sql-explain.html)

Start with mapped scalar columns on the existing point path. Where storage already supplies a JSONB document, this experiment provides no reason to reconstruct it. An HTTP comparison should exercise field visibility, renamed and projected fields, nulls, timestamps, numeric output, string IDs and conditional requests with ETags. Key ordering and whitespace can differ between property encoders even when parsed values are equal.

## Vector tile byte budget

Honua first encodes a full tile, tries again without optional attributes and can then retry with five increasing geometry simplification tolerances. For storage-enforced single Point geometries, topological simplification has no line or polygon vertices to remove. This permits an early exit once the attribute-stripped tile still exceeds the budget. [Honua retry steps](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Db/Postgres/Features/FeatureStore/Services/MvtTileBudget.cs#L13-L25) · [Default tile limits](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Core/Core/Configuration/TileLimits.cs#L12-L36) · [PostGIS simplification semantics](https://postgis.net/docs/ST_SimplifyPreserveTopology.html)

| Point count | Full tile bytes | Stripped tile bytes | Result at the default 512,000-byte budget |
| ---: | ---: | ---: | --- |
| 10,000 | 1,583,244 | 209,621 | Return the tile on pass 2 |
| 30,000 | 4,796,162 | 656,154 | Can refuse on pass 2 instead of pass 7 |

The synthetic tile used zoom 14, explicit feature order, a 4,096-unit grid and a 256-unit buffer. For each point count, all five simplified encodes matched the stripped tile's SHA-256. Two runs reproduced all 14 byte counts and hashes. The six 30,000-point stripped encodes had SHA-256 `6483269fe311dbc8a7941e4b3b6eb0be475394fb871505eebd578d22aea18d10`. These counts describe the path taken when a tile exceeds budget. The traffic share for that path and its effect on HTTP latency remain open. Verify the success and refusal responses through the actual tile endpoint and include a line or polygon layer that fits only after simplification. [Tile probe](point-tiles.sql)

## Where to test next

| Workload | Evidence | Next experiment |
| --- | --- | --- |
| Attribute-filtered points | Attribute predicates account for 60% of the mixed workload. The direct XY GeoJSON writer requires a simple spatial envelope. | Allow eligible 2-D point attribute queries to use the XY writer. Measure allocations, DB CPU and endpoint p95 separately for equality, range and prefix filters. [Eligibility](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.cs#L1155-L1158) · [Workload mix](../../../src/tests/concurrent.js) |
| Concurrency | The December 4 release candidate sustained 398.3 requests/s at 10 clients and 389.8 at 100. Mixed p95 rose from 43.7 to 291.7 ms with six database slots. | Compare four, six and eight total DB slots at matched offered request rates, with a fixed replica count, CPU budget and planner setting. Record p95, completed and dropped requests, 503s, DB CPU and connection wait. [Release run](https://github.com/honua-io/geobench/actions/runs/47397265958) · [Replica experiment](../../../docs/honua-viewport-planning.md) |
| Transactional edits | The outbox writer awaits an insert, then issues a separate update linking the change-log row in the same transaction. | Batch both statements in one database exchange per edited feature. Verify the one-row update invariant and rollback behavior. Compare commit p95 and committed edits/s with concurrent readers. [Outbox writer](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Db/Postgres/Features/Infrastructure/Events/Outbox/PostgresFeatureChangeOutboxRepository.cs#L30-L79) |

## Reproduction

Use a disposable database with PostgreSQL 17.5 and PostGIS 3.5.2. The property run used one database CPU, 768 MiB and the pinned PostGIS image recorded in the earlier evidence. Load the generated GeoBench 100,000-point fixture, then run each SQL file in a fresh psql session. The tile probe creates its own deterministic temporary table. [Image digest and fixture hash](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json) · [Fixture generator](../../../data/small/generate.py)

```bash
psql "$BENCH_DB_URL" -X -f scripts/honua-performance/output/point-properties.sql
psql "$BENCH_DB_URL" -X -f scripts/honua-performance/output/point-tiles.sql
```
