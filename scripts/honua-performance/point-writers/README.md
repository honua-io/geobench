# OGC point properties and paged GeoJSON encoding

| Component | Baseline median | Candidate median | Median reduction within pairs | Pairs improved |
| --- | ---: | ---: | ---: | ---: |
| PostgreSQL point properties, 101 rows | 0.7700 ms | 0.6735 ms | 13.0% | 30/30 |
| In-process GeoJSON encoding, 100 points | 3.0873 ms | 0.9475 ms | 69.1% | 24/24 |
| Calling-thread allocation, 100 points | 410,144 B | 55,152 B | 86.6% | 24/24 |

The two probes measure separate OGC request paths. A bbox point query can use the SQL property projection. An eligible paged attribute query can use the direct GeoJSON writer. The measurements exclude HTTP latency, service throughput and concurrent request behavior. [Candidate server](https://github.com/honua-io/honua-server/commit/873562f6f1de133e49c4d910f6448b013aa592cd) · [Server baseline](https://github.com/honua-io/honua-server/commit/50f4db394ada0525e179295a8ed4205fe253805c)

A later experiment measures property-name reuse in the two raw OGC collection writers across stable, irregular and short pages. [Raw GeoJSON property names](raw-properties/README.md)

## PostgreSQL property projection

The SQL fixture materializes 101 synthetic rows with eleven published fields matching the GeoBench points schema. Both statements read those rows in the same PostgreSQL session. The baseline constructs a JSONB object from field-name/value pairs. The candidate converts a record containing the aliased fields with `pg_catalog.to_jsonb`. Both return canonical JSONB text. Before timing, the fixture checks byte-for-byte equality of the returned texts including each row’s ID. After five warm-up pairs, 30 measured pairs alternate arm order. Each uses `EXPLAIN (ANALYZE, TIMING OFF, SERIALIZE BINARY, FORMAT JSON)`, with JIT disabled and the session time zone set to UTC. The reported execution time includes PostgreSQL result serialization. [Fixture](record-projection.sql) · [Paired SQL measurements](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/record-projection.csv)

The fixture uses literal property names, reads a known page and omits the spatial predicate. Query planning, index selection, Npgsql reads, network transmission and GeoJSON encoding fall outside its timer. The server keeps the key/value projection for JSONB-backed storage and for field names or counts a PostgreSQL record cannot reproduce. Physical field expressions preserve the existing decimal-as-text and masking behavior. [Raw point implementation](https://github.com/honua-io/honua-server/blob/873562f6f1de133e49c4d910f6448b013aa592cd/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.RawPoint.cs)

An earlier experiment returned eight physical columns separately and three fields in residual JSONB. It measured 0.8425 ms versus 0.4900 ms in a separate 30-pair SQL run. That design exposed provider-specific binary result types, including PostgreSQL custom types with no binary output function. The candidate uses a stable text result. The experimental data is retained for interpreting that implementation decision. [Experimental fixture](native-projection.sql) · [Experimental paired measurements](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/native-projection.csv)

## In-process paged point writer

The Release test assembly invokes the production materialized and direct writers in the same process on the same 100 preloaded features. Each has five attributes and a little-endian 2-D WKB point. The collection has an empty links array. Before timing, the fixture checks structural equality of the collection type, all features, count and links. The response timestamp varies with time. Each arm includes per-response schema creation and one reflective call per page. After 150 warm-up pairs, each of the 24 alternating measured pairs writes 20 pages per arm. Baseline samples ranged from 2.175 to 3.511 ms/page and direct samples from 0.696 to 1.198 ms/page. The allocation is the calling thread’s `GC.GetAllocatedBytesForCurrentThread()` delta. The timer includes synchronous encoding and the output buffer. These data exclude database reads, routing, caching, compression and transport. The measured writer code is unchanged in the final candidate. [Fixture](PointWriterProbe.cs) · [Paired writer measurements](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/point-writer.csv) · [Measured server revision](https://github.com/honua-io/honua-server/commit/1e542f07cf83d0b0c5a699901b258b8948380549)

## Server correctness checks

The PostgreSQL integration tests compare complete candidate and baseline rows, including their canonical property text. They exercise masked fields, projected aliases, a high-precision numeric, nested JSON, a padded `char(5)`, nulls and a custom type with text output only. They also warm an auto-prepared bbox, alter its source integer to bigint, and read it again under scoped, borrowed and ambient transactions. [PostgreSQL integration tests](https://github.com/honua-io/honua-server/blob/688f12248fadf06422d8bc573de61799249dca55/tests/dotnet/Honua.Db.Postgres.Tests/Features/FeatureStore/PostgresStorageMappedFeatureReader.RawPointIntegrationTests.cs)

The OGC tests compare rounding and axis order for big- and little-endian points, exercise fallback for Z, M, ZM and non-point geometries, and check omission of an unsupported boolean feature identifier on the paged route. [Point geometry tests](https://github.com/honua-io/honua-server/blob/688f12248fadf06422d8bc573de61799249dca55/tests/dotnet/Honua.Protocols.OgcApi.UnitTests/Source/Features/OgcFeaturesGeometryServicesTests.cs) · [Feature identifier tests](https://github.com/honua-io/honua-server/blob/688f12248fadf06422d8bc573de61799249dca55/tests/dotnet/Honua.Protocols.OgcApi.UnitTests/Source/Features/OgcFeaturesRawGeoJsonTests.cs)

On the final production revision `873562f6`, these filters passed all 11 PostgreSQL integration cases and all 31 OGC cases in the snapshot. The two additional boolean identifier cases in test-only revision `688f1224` also passed when exercised against the same writer in revision `1e542f07`. Run the targeted checks from the Honua Server repository root on its build host.

```bash
dotnet test tests/dotnet/Honua.Db.Postgres.Tests/Honua.Postgres.Tests.csproj \
  --filter 'FullyQualifiedName~QueryGeoServicesRawPointPageAsync'
dotnet test tests/dotnet/Honua.Protocols.OgcApi.UnitTests/Honua.Protocols.OgcApi.UnitTests.csproj \
  --filter 'FullyQualifiedName~OgcFeaturesRawGeoJsonTests|FullyQualifiedName~OgcFeaturesGeometryServicesTests'
```

## Matched HTTP contract probe

The probe runs the baseline and combined managed publishes in succession against one disposable PostGIS 17 catalog on the same loopback port. The three-row source uses a bigint storage key, a separate public string ID, native numeric and timestamp fields, nulls, and a hidden field. Provisioning uses an admin API key to enable anonymous reads, set the display alias `Exact amount` on `amount`, and mark `secret_marker` hidden across the entire layer. All item and conditional item requests are anonymous. The probe covers layer-wide field metadata for anonymous readers. Role- and claim-specific access were outside its scope. The fixture assigns the logical primary-ID role to the string field in the private metadata snapshot and restarts the server before capture. [SQL fixture](http-edge-seed.sql) · [Provisioning and HTTP assertions](http-edge.py) · [Baseline](https://github.com/honua-io/honua-server/commit/50f4db394ada0525e179295a8ed4205fe253805c) · [Combined](https://github.com/honua-io/honua-server/commit/a1b94023db1d2ef744de2260f92df6de40d5d36f)

Both arms run with exact response caching disabled and `OmitWhenExpensive` as the `numberMatched` policy. The client requests the same two points by bbox and by CQL2 equality, both with and without explicit `properties=id,amount,observed_at,note`. An unprojected bbox can use the raw-point property projection. The CQL and explicit-property cases exercise paged requests. For each shape the probe makes two independent GETs and a conditional GET after each one. It compares the complete GeoJSON documents across repeats and builds after dropping the changing collection `timeStamp`. [Runner](run-http-edge.sh)

All 16 ordinary GETs returned 200, and all 16 conditional GETs returned 304 with empty bodies. Each request shape produced identical response bytes across repeats and builds after replacing only the value of the collection timestamp. The weak ETags also matched. The top-level feature IDs were `007-alpha` and `σ-042`. Both builds preserved nulls, omitted `secret_marker` and used the property name `amount` with the display alias configured. [Matched HTTP results and binary hashes](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/http-edge-results.json)

Both builds preserved every digit of `12345678901234567890123.0123456789` on the wire. On the unprojected bbox request they sent it as a JSON string and emitted the public ID only at the feature level. On the other three requests they sent the amount as a JSON number and also included `id` in the properties. The bbox timestamp used `2023-07-01T08:30:00.123456+00:00`. The other shapes returned the same instant as `2023-07-01T08:30:00.1234560Z`. The results include the original decimal text and JSON type for each shape. [Per-shape responses](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/http-edge-results.json)

The current runner also requests an unprojected bbox covering all three points, checking the third point’s negative decimal, timestamp, note and category. The linked December 4 results cover the original four request shapes.

To reproduce with current managed builds, provide the two publish directories, an external Docker volume holding their shared .NET runtime, a free loopback port, a new output directory, and the Honua Server checkout's disposable KMS helper. The helper runs LocalStack on the fixture's Docker network and supplies two distinct AWS KMS keys. The baseline provisions the catalog in the `Production` environment, and both arms read it with the same keys. The runner removes its private database, KMS container and network on exit.

```bash
with-build-lock bash "$evidence/run-http-edge.sh" "$base_publish" "$candidate_publish" \
  "$runtime_volume" 54783 /tmp/honua-point-contract-results "$server/scripts/ci/start-test-kms.sh"
```

For builds from the December 4 archive, omit the KMS helper to provision with the original pinned image.

## Environment and reproduction

Measurements ran on a shared Linux x86_64 host with 64 logical CPUs and an AMD EPYC 7R32. The stable SQL run began on December 5, 2026 at 07:31:03 UTC, with one-minute host load 34.05. The earlier SQL and writer runs began at 07:27:40 UTC with host load 41.57, ending at 27.09. The SQL container had one CPU and 512 MiB, with PostgreSQL 18.6 (Debian 18.6-1.pgdg13+2), PostGIS image tag 18-3.6 and the image digest below. The writer used SDK 11.0.100, runtime .NET 11.0.0 and a Release build. Alternating paired samples on one shared host describe these fixtures only.

From a clean candidate Honua Server checkout, set `evidence` to this directory in GeoBench and use the repository’s authorized build host. The runner starts a disposable PostgreSQL container, and copies the optional writer fixture into the test assembly for the duration of the run. Sample rows are printed in execution order. [Runner](run-probes.sh)

```bash
export POSTGRES_IMAGE=postgis/postgis@sha256:4a43e3c3e5d55b9208240fc71db543b79c638766280c625a425bd0a2390989c4
bash "$evidence/run-probes.sh" "$evidence/record-projection.sql" "$evidence/PointWriterProbe.cs"
bash "$evidence/run-probes.sh" "$evidence/native-projection.sql"
```
