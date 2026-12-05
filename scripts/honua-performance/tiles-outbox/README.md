# Point vector tiles and transactional edits

Both comparisons start at Honua Server `50f4db394ada0525e179295a8ed4205fe253805c`. PostgreSQL 17.5 / PostGIS 3.5.2 ran from `postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6`. These are single-host diagnostics on deliberately narrow workloads.

## Oversized point tiles

Honua can stop after the attribute-stripped pass when a source table enforces a single Point geometry and that pass still exceeds the byte budget. The candidate checks the actual PostGIS typmod. A generic geometry column can hold lines and polygons even if its catalog metadata says Point. Those sources still get the full retry sequence. [Server commit and regression tests](https://github.com/honua-io/honua-server/commit/49ce2dd184a7c45d460f545f85ceca37a063cdcc)

| Ordered SQL fixture | Full bytes | Stripped bytes | Each of five extra simplifications | At 512,000 bytes |
| --- | ---: | ---: | ---: | --- |
| 10,000 single Points | 1,583,244 | 209,621 | 209,621 | Fits after removing optional properties |
| 30,000 single Points | 4,796,162 | 656,154 | 656,154 | Refused |

All six stripped encodes had the same SHA-256 within each fixture. For 30,000 points, median database wall time fell from **1,989.625 to 414.795 ms** across six counterbalanced runs per arm. Both arms encoded the full tile and the stripped tile. The baseline encoded five more tiles at increasing tolerances. The candidate ran the typmod query after the second encode. This isolates database encoder work on one CPU and 512 MiB with a tmpfs data volume. [Parity SQL](../output/point-tiles.sql) · [Timing SQL](tile-timing.sql) · [Hashes, lengths and elapsed times](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/tile-sql.json)

### OGC API tile behavior

The HTTP probe publishes three source tables and requests the same z14 tile over the anonymous OGC API. It decodes each successful vector tile, verifies every expected object ID, counts geometry vertices and checks the property keys. A 20 MB budget establishes the full geometry and properties. A 512,000-byte budget exercises property stripping, explicit size refusal and LineString simplification. The application and database each had one CPU, with 1 GiB and 768 MiB memory limits respectively. A preliminary dense baseline request exceeded the default 60-second deadline on the shared host. The matched checks use a four-minute deadline. Each arm makes one request per case and budget. [Fixture](http-fixture.sql) · [Probe](http-tiles.py) · [Compose settings](http-compose.yml)

| Source | 20 MB control | 512,000-byte budget |
| --- | --- | --- |
| 10,000 Points | HTTP 200, 1,614,992 bytes, 10,000 vertices | HTTP 200, 209,621 bytes, 10,000 vertices |
| 30,000 Points | HTTP 200, 4,907,910 bytes, 30,000 vertices | HTTP 413, problem detail identifies `MaxTileSize` |
| 1,000 LineStrings | HTTP 200, 704,718 bytes, 320,000 vertices | HTTP 200, 24,771 bytes, 2,000 vertices |

Baseline `50f4db394a` and integrated candidate `0accc85aebf2e7fce03f98dab01ae18cb70edf36` returned the same SHA-256 for all five successful responses. Wide-budget responses included `objectid`, `id` and `label`. The smaller successful responses retained `objectid`. The 10,000-point response also matched the ordered SQL probe's 209,621 bytes and SHA-256. Both dense-point refusals returned the same HTTP status, title and detail. That request took 78.367 s on baseline and 3.708 s on the candidate in this single observation. The SQL measurements above repeat the encoder comparison under controlled conditions. All 10 tile budget integration tests passed on the server candidate. [Baseline, wide](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/http-baseline-20000000.json) · [Baseline, tight](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/http-baseline-512000.json) · [Candidate, wide](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/http-combined-20000000.json) · [Candidate, tight](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/http-combined-512000.json)

## Transactional edits with concurrent readers

The candidate puts the outbox INSERT and the matching change-log UPDATE in one Npgsql batch in their existing transaction. It checks the number of rows affected by the UPDATE before signaling. Server integration tests cover transaction visibility, rollback, and errors for both zero and two matched change rows. The two-match test exercises the error paths with and without the event ID uniqueness constraint. [Outbox implementation](https://github.com/honua-io/honua-server/commit/123e862aa8182d796b99e42d0c58a6432d5e42f0) · [Corrected cardinality regression test](https://github.com/honua-io/honua-server/commit/f05d62c6a3132f715e3426e93798433189516279)

| Median of four runs per arm | Separate exchanges | Batched exchange | Change |
| --- | ---: | ---: | ---: |
| Edit transaction p95 | 4.061 ms | 3.682 ms | −9.3% |
| Committed edits/s | 370.55 | 439.38 | +18.6% |
| Concurrent reader p95 including scheduling lag | 2.330 ms | 2.613 ms | +12.2% |

The pgbench script uses extended-protocol pipelining for the same two statements issued by NpgsqlBatch. One unpaced writer updates a seeded feature, executes the actual change-log trigger, records the outbox event and joins the change, then commits. Two readers target 100 combined 16-row point reads/s. Each of eight interleaved nine-second writer runs started with the same 10,000-row fixture. Reader p95 uses only reads completing during the writer interval. Each run compared the count of client-confirmed commits, feature revisions, change rows, outbox rows and exact event/lineage matches. All counts agreed and there were zero failed transactions. The writer gained throughput on this one-CPU host while reader latency increased. The intervals cover database transactions over a local socket on tmpfs. API request handling, durable disk latency, network RTT, multiple writers and multi-replica contention were outside this experiment. [Runnable probe](commit-readers.py) · [Per-run results](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/commit-readers.json)

## Reproduction

Run these commands at the GeoBench repository root. The SQL files create temporary tables in a disposable PostGIS database. The transaction probe creates and removes its own network-isolated Docker container, capped at one CPU and 512 MiB.

```bash
e=scripts/honua-performance/tiles-outbox
psql "$BENCH_DB_URL" -X -f scripts/honua-performance/output/point-tiles.sql
psql "$BENCH_DB_URL" -X -f "$e/tile-timing.sql"
python3 "$e/commit-readers.py" "$HONUA_SERVER_REPO"
```

For HTTP verification, publish the baseline and candidate Honua Server worktrees as framework-dependent Release builds with `-p:PublishAot=false -p:SelfContained=false`. Set `PERF_PUBLISH` to each absolute publish directory in turn. The tested stack used ASP.NET Core and .NET runtime 11.0.0. Populate a fresh runtime volume from a matching SDK or ASP.NET image, then start a private project with an ephemeral loopback HTTP port.

```bash
e="$PWD/scripts/honua-performance/tiles-outbox"
export TILE_FIXTURE="$e/http-fixture.sql"
export COMPOSE_FILE="$PWD/docker-compose.yml:$e/http-compose.yml"
export COMPOSE_PROJECT_NAME=gb-point-outbox-replay
export TILE_RUNTIME_VOLUME=gb-point-outbox-replay-runtime
export HONUA_IMAGE=ghcr.io/honua-io/honua-server@sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2
export POSTGIS_IMAGE=postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6
docker volume create "$TILE_RUNTIME_VOLUME"
docker run --rm -v "$TILE_RUNTIME_VOLUME:/runtime" mcr.microsoft.com/dotnet/aspnet:11.0.0 \
  sh -c 'cp -a /usr/share/dotnet/. /runtime/'

# Set PERF_PUBLISH, then run once with each budget for each server binary.
export TILE_BUDGET=512000  # wide control: 20000000
docker compose --profile honua up -d --wait honua
binding=$(docker compose port honua 8080)
python3 "$e/http-tiles.py" "http://localhost:${binding##*:}" --budget "$TILE_BUDGET"

# After both binaries and budgets have completed, remove this private fixture.
docker compose --profile honua down -v
docker volume rm "$TILE_RUNTIME_VOLUME"
```
