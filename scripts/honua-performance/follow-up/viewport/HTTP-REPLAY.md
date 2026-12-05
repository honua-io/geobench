# Replaying mixed HTTP traffic with the viewport planner option

This experiment runs the same Honua binary with
`Database__ForceCustomPlanForPointViewports` set to `false` and `true`.
It compares two layouts of the same 100,000 points. The seed uses insertion-order
IDs. The second layout assigns IDs in longitude, latitude and original-ID order.
Here, the option applies to bounding-box requests for the first 100 points. The
three attribute-only request classes share the same database and admission
queue. [Honua planner](https://github.com/honua-io/honua-server/blob/94ff8dc13a1127808c5665e7e3bf051872ddc749/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.Planner.cs#L82)

## Results

Keep the point-viewport planner option off for this workload. With geographic
IDs, forcing custom plans reduced throughput and increased both mixed and
bounding-box p95 in every paired comparison. On seed IDs at eight clients,
two of three pairs also slowed. At 24 clients on the seed, the medians moved
in the other direction, but only one of three pairs improved both throughput
and mixed p95. The three pairs ran on a shared host and show the run-to-run
spread relevant to this decision. A deployment with a different viewport
distribution or query mix needs its own paired measurements.

The table shows the median of the three runs with the option off and then on.
Each percentage compares those two medians. Latencies are medians of the
three run-level 95th percentiles.

| ID layout | Clients | Mixed requests/s | Mixed p95 (ms) | Bbox p95 (ms) |
| --- | ---: | ---: | ---: | ---: |
| Seed | 8 | 62.1 → 46.6 (-25.0%) | 205.2 → 307.6 (+49.9%) | 212.4 → 310.1 (+46.0%) |
| Seed | 24 | 52.1 → 60.4 (+15.8%) | 620.4 → 611.8 (-1.4%) | 635.2 → 611.5 (-3.7%) |
| Geographic | 8 | 40.8 → 37.0 (-9.2%) | 294.2 → 435.2 (+47.9%) | 306.8 → 519.0 (+69.2%) |
| Geographic | 24 | 45.9 → 31.7 (-31.0%) | 802.1 → 1103.4 (+37.6%) | 799.5 → 1145.4 (+43.3%) |

### Paired observations

Each cell lists the off / on values for the same round and concurrency.

| ID layout | Clients | Pair | Mixed requests/s | Mixed p95 (ms) | Bbox p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Seed | 8 | 1 | 63.4 / 71.0 | 213.1 / 190.0 | 222.4 / 195.4 |
| Seed | 8 | 2 | 58.9 / 46.6 | 205.2 / 353.0 | 205.6 / 344.5 |
| Seed | 8 | 3 | 62.1 / 45.4 | 204.4 / 307.6 | 212.4 / 310.1 |
| Seed | 24 | 1 | 53.6 / 60.4 | 593.6 / 611.8 | 596.0 / 611.5 |
| Seed | 24 | 2 | 51.4 / 78.4 | 620.4 / 477.8 | 635.2 / 477.1 |
| Seed | 24 | 3 | 52.1 / 38.4 | 647.6 / 954.2 | 681.2 / 964.5 |
| Geographic | 8 | 1 | 40.8 / 37.0 | 294.2 / 435.2 | 306.8 / 520.5 |
| Geographic | 8 | 2 | 37.0 / 33.7 | 341.3 / 431.9 | 366.0 / 519.0 |
| Geographic | 8 | 3 | 61.5 / 37.8 | 209.3 / 484.1 | 230.4 / 509.4 |
| Geographic | 24 | 1 | 33.5 / 31.7 | 1012.5 / 1103.4 | 1054.0 / 1145.4 |
| Geographic | 24 | 2 | 45.9 / 37.8 | 802.1 / 976.7 | 799.5 / 1005.6 |
| Geographic | 24 | 3 | 50.9 / 28.7 | 793.9 / 1436.9 | 792.2 / 1510.6 |

All 14,400 measured requests and 2,400 warmup requests returned HTTP 200 and
passed the ordered-ID and response-shape oracle. The 252 additional fixed
pages passed the coordinate and property checks. All 252 matching conditional
requests returned HTTP 304 with an empty body, and all 180 available
continuation pages passed. The fixed-page hashes and entity tags matched across
all six arms per layout.

## Method

Each measured cell sends the same 600 anonymous OGC API Features requests.
The deterministic traffic mix produces 240 shifted hotspot bounding boxes,
180 category equalities, 120 temperature ranges and 60 escaped feature-name
prefix searches. The 600 requests use 416 distinct URLs. All 240 boxes are
distinct, and all 600 entries have at least 101 matching features. Each timed
request returns the first 100 and a next link. Sparse and empty boxes run only
in the separate contract checks. The k6 shared-iterations executor
keeps eight or 24 clients active until the fixed request set completes.
Client-side response validation runs between requests, so the rates describe
this client as well as the service. [Workload generator](../../admission/arrivals.js)

The runner takes three paired measurements at each concurrency and layout. It
restarts the managed app for each policy arm, checks fixed pages, and then sends
the same 200 warmup requests with eight clients. On the seed fixture the arm
order is off/on, on/off, off/on. The geographic fixture reverses each pair.
The middle pair runs the 24-client cell first. PostgreSQL stays up across
pairs. The geographic rewrite updates the IDs in place and runs
`VACUUM ANALYZE`. The total table and index footprint grew from 38.2 MB to
115.0 MB after the rewrite. Compare policies within each layout.

The private stack caps PostgreSQL and Honua at one CPU and 1 GiB each, with a
fixed admission limit of six concurrent queries. The connection pool ranges
from three to six. The k6 container has two CPUs and 768 MiB. The exact
response cache is disabled. The count policy is `OmitWhenExpensive`.
The run used PostgreSQL 17.5, PostGIS 3.5.2 and managed .NET 11.0.0. The
PostGIS/all-protocols Honua publish came from commit
`94ff8dc13a1127808c5665e7e3bf051872ddc749`. Its sorted file checksum manifest
hashed to `be07ffed453941b874aa250356d7cdab1977106985d332d15d583e537c1ee719`.
The runtime files matched
`mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea`.
The setup script pins the k6, PostGIS and bootstrap image digests.

For each generated URL, Python independently filters and orders the seed and
finds up to 101 matching IDs. k6 checks each returned ID in order, the HTTP
status, collection shape, feature count, geometry shape and next-link
presence. Before each arm a separate 21-case oracle checks exact coordinates
and selected properties, follows continuation links where present and verifies
conditional GETs. Each case's response hash after removing `timeStamp` and its
entity tag must match across the six arms per layout.

## Reproduce

From the GeoBench root, supply a framework-dependent managed publish, a Docker
volume containing its matching ASP.NET Core runtime, a free loopback port and
a new output directory in an existing parent.

```bash
scripts/honua-performance/http-read/reproduce-http.sh --viewport-replay \
  "$PUBLISH" "$RUNTIME_VOLUME" "$HTTP_PORT" "$OUTPUT_DIR"
```

The runner creates and removes its own Compose project and database volume.
`viewport-http.csv` contains the 24 measured cells. `raw/` contains the
request corpus, both oracles, PostgreSQL fixture details, k6 summaries and
contract fingerprints. `provenance.txt` records the binary, images and actual
container option for every arm. [Performance investigation](https://github.com/honua-io/honua-server/issues/10491)
