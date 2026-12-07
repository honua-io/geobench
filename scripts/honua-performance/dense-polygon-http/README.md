# Dense polygon tile retries under concurrent HTTP requests

Two clients request the same uncached OGC vector tile with a 512,000-byte budget. The serial reader repeats feature selection, projection and clipping for each simplification tolerance. The grouped reader uses the same full and attribute-stripped passes, then materializes projected and clipped features once for the remaining geometry retries. The comparison isolates the change between the serial parent and grouped candidate. [Server change](https://github.com/honua-io/honua-server/commit/2e5a7ecd912a73f03080dd5e26d6d5a4d12fd85d)

## Fixture and measurement

The layer contains 1,000 serrated polygons in SRID 4326, including 200 that cross the tile's western buffer. Each arm serves anonymous requests to `/ogc/tiles/collections/{layerId}/tiles/WebMercatorQuad/14/8192/8192?f=mvt`. The full tile encodes 698,318 bytes. The fourth pass, at 8× simplification tolerance, is the first that fits. The accepted body contains all 1,000 IDs in order, 4,000 vertices and only the `objectid` property. The probe decoded one 29,771-byte response from each server during warm-up. Every timed response had to match HTTP 200, the MVT media type and the exact SHA-256 of that accepted tile. [Fixture and all-pass comparison](../follow-up/tiles/README.md) · [HTTP probe](probe.py)

The fresh Compose project starts two managed Honua hosts sharing one private PostgreSQL 17.5 / PostGIS 3.5.2 database on a Docker Desktop ext4 volume. Each app has 1 CPU and 1 GiB. The database has 2 CPUs, 1.5 GiB of memory, 128 MiB shared buffers and 4 MiB work memory. Query JIT and parallel gather workers are disabled. Both hosts use fixed admission of six, connection pool size 3–6 and disabled exact-response caching. The counter delta around every wave independently checks that each request reached the tile SQL.

Each of six blocks runs both arms. The starting arm alternates. Two clients synchronize at a barrier and request the same tile concurrently within each wave. Only one arm receives tile traffic at a time. HTTP latency runs from immediately before the request through body receipt. Throughput divides all verified requests by the sum of the measured wave durations. The p95 is a linearly interpolated estimate from 12 samples per arm. The JSON records both request durations, each wave's elapsed time and statement counters for every block. PostgreSQL temporary blocks read and written measure traffic to the temporary file through the operating system cache. Physical-device traffic was outside this measurement. [Raw waves and summary](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/honua-dense-polygon-http-20261205.json)

## Results and decision

| At two concurrent clients | Serial | Grouped |
| --- | ---: | ---: |
| Verified HTTP 200 responses | 12 | 12 |
| HTTP errors | 0 | 0 |
| HTTP p50, s | 37.02 | 32.04 |
| HTTP p95, s | 40.14 | 41.82 |
| Requests/s in measured waves | 0.05493 | 0.06220 |
| Tile SQL calls/request | 4 | 3 |
| Mean tile SQL execution time/request, s | 36.03 | 31.33 |
| Temporary MiB read/request | 0.00 | 14.77 |
| Temporary MiB written/request | 0.00 | 19.75 |

Grouping reduced paired median HTTP latency by 13.8% across the six blocks (range −7.5% to 26.6%, 5/6 faster). Pooling the requests, p95 rose 4.2% and throughput rose 13.2%. Each grouped request added 1,890 temporary blocks read and 2,528 written. The serial path recorded zero temporary blocks throughout.

The earlier SQL comparison found that grouping from the first geometry retry reduced deep-retry time by 26.53% on LineStrings and 24.03% on polygons, in six of six paired blocks for each. Grouping from the full pass slowed both 1,000-feature full-fit cases in all six blocks. Every tested plan that reused materialized geometry spilled to temporary storage on the deep fixture. [Outcome-by-geometry matrix and EXPLAIN counters](../follow-up/tiles/README.md)

Retain serial retries as the default. Limit further evaluation of the grouped plan to deployments that repeatedly encounter deep polygon retries and can measure their tail latency and temporary I/O capacity. This benchmark deliberately selects deep overflow on a single tile. Its request share and local cached-volume latency cannot establish a service-wide gain or predict a deployment's storage behavior. Honua already skips redundant geometry retries after stripped overflow for an enforced single-Point column in the default version. Lines, polygons and generic geometry columns can produce a smaller valid tile at a later tolerance. The observed polygon fits for exactly that reason. [Point-type guard and tests](https://github.com/honua-io/honua-server/commit/49ce2dd184a7c45d460f545f85ceca37a063cdcc) · [Point and line HTTP outcomes](../tiles-outbox/README.md)

## Reproduction

Publish Honua Server at serial commit `94ff8dc13a1127808c5665e7e3bf051872ddc749` and grouped commit `2e5a7ecd912a73f03080dd5e26d6d5a4d12fd85d` in two worktrees. The measured grouped assembly was built from snapshot `d01367320168c8660166ca9d38b26819aaa9bd57`, which has the identical server source tree and differs from the grouped commit in two integration test files. The summary records both measured Honua.Postgres.dll hashes. Both hosts use .NET and ASP.NET Core 11.0.0.

Run the following publish in each Honua Server worktree with its SDK. Set `serial_publish` and `grouped_publish` to the resulting absolute publish paths.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -m:4 -o artifacts/perf-managed
```

From the GeoBench root, populate a new runtime volume and run the comparison. Use a new output directory each time. On the shared Honua host, reserve the shared slot with `with-build-lock` for the replay.

```bash
runtime=$(docker volume create)
docker run --rm -v "$runtime:/runtime" \
  mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea \
  sh -c 'cp -a /usr/share/dotnet/. /runtime/'
scripts/honua-performance/dense-polygon-http/run.sh \
  "$serial_publish" "$grouped_publish" "$runtime" /tmp/geobench-polygon-http-1
docker volume rm "$runtime"
```

The driver pins both container images, provisions the deterministic fixtures, and removes the private app containers and database volume on exit. The output directory retains the raw waves, decoded warm-ups, database settings, assembly hashes and summary. [Driver](run.sh)
