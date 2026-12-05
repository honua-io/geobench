# Prepared-plan history across first-page limits

The server at `0accc85aebf2e7fce03f98dab01ae18cb70edf36` prefixes both eligible serial-only and forced-custom reads with `SELECT ALL`. In `PostgresStorageMappedFeatureReader.cs`, `AppendPagination` passes the first-page limit and offset as parameters. The captured raw SQL used here has `LIMIT $16 OFFSET $17`. With identical projections and zero offsets, a size-50 page binds 51 and 0, and a size-100 page binds 101 and 0. Both execute the same statement text. The PostgreSQL raw-attribute projection in this replay matches the planner-only HTTP arm. [Captured SQL and example bindings](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-feature-scaling-20261204.json)

## Protocol

The replay runs four histories on one physical connection. Independent prepared-statement names separate the arms. Twelve samples cycle New York viewport widths of 0.1°, 5° and 30°. Within each sample, the size-50 control runs first. The pre-isolation candidate (`mixed`) executes a forced-custom size-100 page followed by an automatic size-50 page of the same width. The original serial-only planner (`mixed_auto`) executes the same two sizes with automatic planning throughout. The isolated candidate (`isolated`) uses the same settings and order as `mixed`, with distinct prepared statements for the two page sizes. Both final HTTP builds, planner-only `fd36da752a` and combined `a1b94023db`, use the exact prefix `SELECT ALL /* honua:custom-point-viewport */` for the forced candidate and `SELECT ALL` for eligible serial-only reads. The replay uses those prefixes. Each execution uses its own transaction with serial planning, matching the scope of the server's two-command batch. The script records PostgreSQL's generic and custom counters, actual rows, execution-plan shared blocks and index names for each call. It uses the same table statistics and shared buffers for all histories. [SQL replay](prepared-page-history.sql)

## Observations

On PostgreSQL 17.5 and PostGIS 3.5.2, the explicit statement marker restored the size-50 control's plan choice, access path and returned row count on all 12 executions. Cumulative generic and custom plans for each history depend on both the physical connection and bind sequence. The table counts choices per page size. Block totals include both shared hits and shared reads from the execution plan root. [All 84 executions](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/prepared-page-history.csv)

| Prepared history | Page size | Custom / generic calls | First generic call for this size | Shared blocks across 12 calls |
| --- | ---: | ---: | ---: | ---: |
| Size 50 alone | 50 | 5 / 7 | 6 | 14,878 |
| Original, both sizes automatic and sharing | 50 | 2 / 10 | 3 | 20,659 |
| Earlier forced 100, automatic 50 sharing | 50 | 2 / 10 | 3 | 20,659 |
| Final marked 100, independently automatic 50 | 50 | 5 / 7 | 6 | 14,854 |
| Original, both sizes automatic and sharing | 100 | 3 / 9 | 4 | 17,678 |
| Earlier forced 100, automatic 50 sharing | 100 | 12 / 0 | — | 368 |
| Final marked 100, independently automatic 50 | 100 | 12 / 0 | — | 368 |

For size 50 in the two shared histories, the third execution at 30° selected a spatial bitmap scan over 3,031 shared blocks. The standalone and isolated size-50 statements used the primary key and touched 15. At 5° on the fifth execution, the same comparison was 2,819 vs 30 blocks. The original and earlier forced candidates produced identical size-50 choices for this input order. The first size-50-only call ran first on the fresh fixture and touched 36 blocks, compared with 12 for its isolated counterpart. The size-50-only and isolated arms had identical block counts on each of the remaining 11 calls. After the fifth use, the standalone and isolated size-50 statements also chose generic plans. This replay establishes the effect of the marker on this connection and bind sequence. [Per-call plan and block counts](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/prepared-page-history.csv)

## Reproduce

Generate `data/small/init.sql` with `python3 data/small/generate.py` from the GeoBench root. The fixture used here has SHA-256 `152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276`. This shell snippet loads it in a temporary network-isolated PostgreSQL container and prints the CSV. Run the whole snippet under the host build lock on shared infrastructure.

```bash
set -eu
db=$(docker run --rm -d --network none --cpus 1 --memory 1g \
  --tmpfs /var/lib/postgresql/data:rw,nosuid,size=500m \
  -e POSTGRES_DB=geobench -e POSTGRES_USER=geobench -e POSTGRES_HOST_AUTH_METHOD=trust \
  postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6 \
  postgres -c max_connections=200)
trap 'docker stop -t 2 "$db" >/dev/null' EXIT
for _ in {1..90}; do
  if docker exec "$db" pg_isready -h 127.0.0.1 -U geobench >/dev/null; then break; fi
  sleep 1
done
psql=(docker exec -i "$db" psql -X -q -v ON_ERROR_STOP=1 -U geobench -d geobench)
"${psql[@]}" < data/small/init.sql >/dev/null
"${psql[@]}" < scripts/honua-performance/http-read/prepared-page-history.sql
```

The histories begin at explicit `PREPARE`. The SQL replay gives the final marker its own prepared statement explicitly. The server integration test `PostgresBoundedSpatialPlannerIntegrationTests.RawPoint.cs` at `fd36da752a` and `a1b94023db` exercises statement identity through Npgsql. An actual Npgsql connection first accumulates enough uses to auto-prepare and can see different bind values, client request orders and physical data layouts. PostgreSQL samples table statistics when the generated SQL runs ANALYZE after loading the fixture. Recorded query timings include EXPLAIN instrumentation. The CSV supports comparisons of plan choices and database work for this specific bind sequence.
