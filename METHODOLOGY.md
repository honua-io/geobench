# GeoBench Methodology

This document describes how GeoBench ensures fair, reproducible comparisons between geospatial feature servers.

## Principles

1. **Vendor-neutral**: No server gets special treatment. All use the same dataset, database, network, and resource constraints.
2. **Reproducible**: Deterministic dataset (seed=42), pinned Docker image versions, published system cards. Anyone can replicate results.
3. **Transparent**: All configuration is public. Server-specific tuning is documented, not hidden.

## Environment

### Complete Isolation

Each server runs against its **own dedicated PostGIS instance** initialized from the same
deterministic dataset. The source `bench_points` table has identical data, source indexes, and
statistics in every database. Server adapters may create product-specific serving objects, such as
published layers, materialized feature-store rows, or equivalent expression indexes, but those
objects must be disclosed in the adapter and system card. The orchestrator starts one server at a
time (PostGIS + server + k6), runs all benchmarks, then tears the stack down completely before
starting the next server. No shared database, no shared buffers, no connection slot contention.

- **PostGIS image**: `postgis/postgis:17-3.5`
- **Dataset**: 100K point features, 10 attribute fields, GiST spatial index + btree attribute indexes
- **Statistics**: `ANALYZE` run after data load

### Resource Constraints

Every server container runs with identical Docker resource limits:

| Resource | Server Containers | PostGIS | k6 (load generator) |
|----------|------------------|---------|---------------------|
| CPU | 4 cores | 4 cores | 4 cores |
| Memory | 4 GB | 4 GB | 4 GB |

Limits are enforced via Docker Compose `deploy.resources.limits` (requires Compose v2).

### Network

All containers share a single Docker bridge network. k6 runs inside the same network to eliminate host networking variance. External port mappings exist only for debugging.

## Configuration Tiers

Results can be reported at multiple named profiles:

- **Default**: Server's shipping defaults. No tuning. Tests the out-of-box experience.
- **Bounded baseline**: Explicit, fixed database admission/pool caps intended to keep aggregate
  PostGIS pressure comparable across servers.
- **Tuned**: Server maintainer's recommended production configuration for the given hardware.

Every published result must name the profile and disclose exact server settings in report metadata.
Do not describe a tuned profile as the bounded baseline if active database budgets differ.

### Application logging

Both servers suppress routine request logs during the bounded comparison. Honua uses
`HONUA_BENCHMARK_QUIET_LOGS=true`. Before publishing layers, the GeoServer adapter uses
the [logging API](https://docs.geoserver.org/latest/en/user/rest/api/logging.html) to select
the [stock production profile](https://github.com/geoserver/geoserver/blob/b7a3cd39a088dc70f29a1928b9f072ea3e3d477b/src/main/src/main/resources/PRODUCTION_LOGGING.xml).
This profile sets the root, GeoServer and GeoTools loggers to WARN and Spring and GeoWebCache
to ERROR. Console and rolling file diagnostics remain enabled.

GeoBench calls this setting `geoserver-production-v1`. Before activating the profile,
the adapter checks its SHA-256 against the value pinned in `scripts/geoserver_logging.py`
and documented in `system-cards/geoserver.json`. The runners
read the active level, console setting and profile digest before and after measurement,
outside timed requests. Standard and GeoTIFF runs save `geoserver-logging-before.json`
and `geoserver-logging-after.json`. WMS raster runs include these observations in each
GeoServer resource snapshot. Missing or changed settings invalidate a comparison.
Standard and raster runs also reject explicit JVM overrides that transfer logging
control away from GeoServer or select a different Log4j configuration. Heap and
garbage collection settings remain tunable.
Use a fresh results directory for GeoServer. Earlier measurements cannot be certified
by inspecting a new container.

## Warmup Protocol

By default, every test category begins with a 60-second warmup phase under sustained load before
measurement starts. Individual benchmark campaigns may override warmup duration, but the effective
duration must be recorded in `benchmark-metadata.json` and applied equally to all selected servers.
Warmup normalizes:

- JVM JIT compilation (GeoServer)
- Connection pool ramp-up
- OS page cache warming
- PostGIS query plan caching

The warmup phase uses the same query patterns as the measurement phase. Some scripts cap warmup VUs
to reduce setup-time overload; that cap is identical for each selected server. Warmup data points
are excluded from reported metrics.

## Caching Policy

- **GeoWebCache / tile caches**: Enabled only for explicit tile-cache rows such as `wmts`.
  During setup the GeoServer adapter reads the full `geobench:bench_points` layer,
  sets its cache flag according to the selected tracks (WMTS or MVT needs it enabled),
  and fails if it cannot verify the setting. This check covers the point layer at setup time.
  Non-tile rows do not use tile-cache results as a baseline feature/query or render result.
- **Exact response and generic query-result caching**: Default off for baseline rows. Arbitrary
  bbox, geometry, nearest/distance, spatial predicates, OData `geo.*`, static map bbox, and export
  requests are high-cardinality paths; they should measure indexed execution under warm service
  state unless a separate cache-assisted track is explicitly declared.
- **Metadata/catalog caching**: Allowed when it is part of normal service operation, but it must be
  disclosed separately from exact response caching.
- **PostGIS shared buffers and OS cache**: Allowed after warmup. They are part of steady-state
  database execution, not a hidden application response cache.

### Cache Tier Taxonomy

GeoBench treats caching as a measurement dimension, not a single yes/no setting. Different cache
roles answer different questions and must be published separately.

- **Baseline**
  No dedicated external cache product is added for the row, and no server answers from a stored
  query result. Honua's reuse of remembered table totals is therefore turned off. Metadata caches,
  database buffers, OS page cache, and warmed execution plans are still part of steady-state
  behavior after warmup.
- **Warm Service State**
  The same baseline stack interpreted explicitly as warmed steady-state service behavior after the
  standard warmup period.
- **Warm Tile Cache**
  Tile requests are intentionally served from a warmed tile cache. This is valid for tile
  protocols such as WMTS and should be interpreted as a delivery/cache row, not a render row.
- **Cache-Assisted Product Track**
  A product's natural cache layer is introduced on purpose, such as GeoWebCache blobstores,
  Redis-backed response caches, MinIO/object-store-backed caches, CDN-like layers, or Honua's
  remembered table totals. These rows
  are useful, but they are not vendor-neutral unless each server is tested with an equivalent
  cache role.

### Cache Tier Rules

- Every published row must declare its cache tier.
- Cache tiers must not be mixed within the same comparison table.
- Use `Warm Tile Cache` for WMTS only when both servers actually serve cached tiles.
  Repeated requests with different native cache behavior belong in a separate diagnostic row.
- Each tile track declares one cache tier per server in `config/full-suite.json`
  (`native_tile_delivery`). The declaration must agree with the sampled response headers. On every
  tile level, at least 90% of the sampled measured requests must be cache hits for `warm_tile_cache`.
  Warmup misses fill the cache and do not count. A run with more misses is not a cache tier. A server
  declared `render_per_request` must show no hit in any sample (`Geowebcache-Cache-Result`,
  `Cache-Status`, `X-Cache` or `Age`) and an explicit miss or bypass in every measured sample. A
  server that sends none of these headers can only be declared `no_hit_observed`. Honua sends none
  on the tile tracks, so the plan declares that tier for it.
- A tile row has unconfirmed tiers unless sampled headers confirm `warm_tile_cache` or
  `render_per_request` for both servers. `no_hit_observed`, a missing declaration, missing headers and
  headers that contradict the declaration are all unconfirmed. The loss ledger then lists every Honua
  loss and marks Honua's throughput and latency leads and near-ties `diagnostic`. The same applies when
  only GeoServer's tier is unconfirmed, because its cache may not have been warm. The suite review keeps
  unconfirmed WMTS rows out of `equal_work`.
- While tiers confirmed by headers differ, throughput and latency are diagnostic with the reason `cache tier
  mismatch: warmed tile cache vs render per request`, never a win or a loss. Explicit errors
  are still disclosed, and a server over the [error budget](#error-threshold) fails its own cell.
- When both servers have the same verified tier, WMTS rows are comparisons again. Vector tile rows
  stay diagnostic at any tier because edge features and compression can differ.
- `OGC API Features`, `WFS`, `GeoServices query`, and primary `WMS GetMap` rows belong in the
  `Baseline` / `Warm Service State` interpretation unless a dedicated cache layer is explicitly
  added and disclosed.
- Newer Honua versions may answer an exact, unfiltered table total from a memo kept on each database
  session. The memo is reused only while the backend and the database snapshot are unchanged, so any
  completed write transaction on the database instance invalidates it. On a dataset with no writes,
  and with nothing else writing to that instance, it always hits once a session has stored it.
  Filtered counts do not use it. This is a stored result, so it is not part of the `Baseline` tier:
  - Baseline runs set `Database__ReuseTableTotals=false` on Honua. `docker-compose.yml`, every
    ordinary feature campaign profile and the full suite plan do this. The benchmark metadata, the
    container receipt and the system card record it.
  - The SQL evidence of a baseline feature campaign rejects any statement that can read or store a
    remembered total. An image that is older than the setting but remembers totals ignores the
    variable and fails this check.
  - The feature check also needs one count of the whole table for each request that asks for its total.
  - `run-benchmark.sh` compares the requested setting with the one the container received, then probes
    Honua before the load. The probe turns on statement logging and sends each measured request for a
    whole-table page more often than Honua has pooled connections. Any use of a remembered total, or a
    failed or incomplete probe, stops the run.
  - GeoServer counts the matches for every page it returns. It has no setting to leave the count out
    (see `docs/evidence/geoserver-source-review-20260928.md`). Equal work therefore requires Honua to count
    as well, so `Exact` is the default for both of Honua's count policies in every comparison path.
  - A run under `OmitWhenExpensive` (OGC API Features) or `UnknownWhenExpensive` (WFS) is the separate
    diagnostic configuration `omitted_totals`. On the OGC API Features and WFS tracks, which these two
    settings govern, Honua's leads and ties are then `diagnostic` and its losses are still listed. The report, the fairness audit and the loss
    ledger give the reason. A run whose container policy is not recorded is treated the same way.
  - The count policy that the container received decides what the probe expects, and the receipt records
    it for each route in `count_policies`. Under `Exact`, each response needs an exact total, and PostgreSQL
    must count the table for that page: in the page statement or on the same database session. One session
    must answer each route at least twice. Under an omitting policy a
    response may still hold a total. The receipt records this for each route in `returned_totals`: a returned
    total needs its own source count as under `Exact`, and an omitted one needs none. The run stays the
    diagnostic configuration `omitted_totals` either way. Under every policy each request needs a page read in one of the pinned statement layouts.
  - Each run has a random nonce. The receipt and the log markers hold it, and the receipt also holds the
    container ID, the harness commit, the request URLs and the SHA-256 of the log. Replay checks all of them.
  - The probe never writes its raw statement log to the result directory, not even when it fails. Feature
    campaigns still write a raw `source-query.log` to theirs. The release workflow runs no feature campaign,
    and publishing refuses that file.
  - Publishing a `run-benchmark.sh` run that includes Honua needs a nonce in the metadata, and a verified
    tier and both count policies in the report. This holds for every track except `wmts`, `mvt-tiles`, `wcs`
    and `cog-export`, so WMS-only runs from before the probe are refused as well, and so is a run that
    records no tracks. Such runs must be measured again. Publishing also refuses a report whose servers,
    results, nonce, count policies or other run metadata differ from `benchmark-metadata.json`.
  - The published log keeps only the markers, the pinned statements and their numeric binds. The probe checks
    the full log first, then replaces every other entry. Publishing refuses a log that holds anything else
    and replays the packaged probe from the package's own files.
  - Every other server of the run receives the same number of matching requests before its load, without
    statement logging. The receipts are `geoserver-table-total-requests.json` and
    `qgis-table-total-requests.json`. Honua's requests run with statement logging on, which
    is restored before the load.
  - Reports, the fairness audit and the loss ledger take the tier from those receipts, not from the
    requested setting. Without valid receipts the tier is `unverified`. Honua's losses are then listed
    and its leads and near-ties are `diagnostic`, and the report is not valid. This includes archives that
    predate the probe.
    Tile, WCS and COG export tracks request no table total and need no probe.
  - Known limits of this evidence:
    - The probe allows extra counts. They cost Honua time and cannot help it.
    - The k6 result files do not hold the run's nonce. Metadata, runtime receipt and probe that were moved
      together from another run would still verify beside them.
    - Only the probe itself checks the entries that it replaces in its log. Replay cannot see what they held.
    - A failed fairness audit stops a run only in strict mode. The report is invalid all the same, and
      publishing refuses an audit with a `FAIL`.
    - No statement log checks GeoServer's counts. They rest on the source review and on k6, which
      requires an exact total in GeoServer's responses under `Exact`. k6 does not
      require a total from QGIS, because its filtered requests use WFS 1.1.0. k6 also does
      not compare the number of matches for QGIS's bbox, equality and range requests with the fixture.
      There it checks only that each returned feature matches the request, that no feature repeats, and that
      a total, if present, fits the page size. A QGIS page with too few matches could pass. The other
      strict checks apply to QGIS too, including the row count of unfiltered pages and prefix searches.
    - The two count settings do not reach the GeoServices tracks, and nothing here compares how each server
      counts there.
  - A run cannot resume Honua results that were measured with another setting or image, or without valid
    receipts.
  - Runs with reuse on are a separate `Cache-Assisted Product Track`. Select a feature campaign
    profile whose name ends in `remembered-totals`, or set `HONUA_REUSE_TABLE_TOTALS=true` for
    `run-benchmark.sh`. Reports give these rows the tier `cache_assisted` with the reason. The loss
    ledger marks Honua's leads and near-ties `diagnostic` and still lists its losses. They never
    count as wins or `equal_work`.
- Newer Honua versions may also compute an exact, unfiltered table total with a scan that skips the
  aggregate work for most rows. The previous total is only a starting hint for how many rows to skip.
  The same statement still scans every row, and the total never comes from stored state. This is not
  a result cache.
- Cache-assisted spatial/render rows require an explicit run-time override. This prevents a
  high-cardinality spatial response cache from accidentally being published as a baseline result.
- A local Redis or MinIO sidecar is valid only as a separate `Cache-Assisted Product Track`,
  because local Docker cache behavior is not the same thing as managed cloud cache behavior.

## Measurement

### Tool

[k6](https://k6.io/) — scriptable load generator with native JSON metrics output.

### Duration & Runs

- **Default measurement window**: 120 seconds per test scenario
- **Runs**: 5 independent runs per server/test combination
- **Reported value**: Median across runs (eliminates outliers)

Shorter or longer campaign-specific windows are valid only when the same window is applied to all
selected servers and recorded in `benchmark-metadata.json`.

### Metrics

| Metric | Definition |
|--------|-----------|
| req/s | Successful responses per second. Explicit errors and wrong answers are excluded |
| p50 | 50th percentile of `http_req_duration` over successful responses (ms) |
| p95 | 95th percentile of `http_req_duration` over successful responses (ms) |
| p99 | 99th percentile of `http_req_duration` over successful responses (ms) |
| explicit error rate | Percentage of measured requests that failed openly. See [Error Threshold](#error-threshold) |

All latency measurements are client-side (k6), including Docker bridge network time (sub-millisecond, identical for all servers).

### Concurrency Levels

The `concurrent` test ramps through: 1, 10, 50, 100 virtual users (VUs). Each level uses the same
configured measurement window as other selected scenarios after warmup.
The mix is 40% viewport bbox, 30% equality, 20% range, and 10% LIKE. Reports include a workload
breakdown when the k6 summary export contains both `concurrency` and `workload` tags; this is the
preferred view for diagnosing p95/p99 tails.

Prefix LIKE filters escape wildcard characters in the deterministic prefix value, then append `%`.
That makes the LIKE row a literal prefix lookup instead of accidentally broadening values such as
`feature_999` through `_` wildcard matching.

### Viewport BBox vs Exact Spatial Predicates

The `spatial-bbox` benchmark is a viewport/windowing row. It represents map browsing and feature
window reads, and its validator allows a small edge tolerance (`BBOX_TOLERANCE_DEG`, default
`0.0001`) to avoid turning floating-point envelope edge cases into false failures.

Exact spatial predicates are a separate benchmark family. `Intersects`, `Contains`, `Within`,
distance/nearest, CQL2 spatial functions, and non-envelope geometry filters must keep strict
predicate semantics and should not use the viewport bbox fast path.

### Error Threshold

Every request has one of three outcomes:

| Outcome | Meaning | Tolerance |
|---------|---------|-----------|
| Success | The response passed every check | |
| Explicit error | The server or connection failed openly: a status outside 2xx, a timeout or failed transfer, a request that never completed, or a protocol exception report in place of the requested format | At most 0.1% of the requests in a measurement |
| Wrong answer | The response claims success but fails a check: wrong count, IDs, order, totals, image or dimensions, or an empty, malformed or unexpected body, including one that cannot be decompressed | None, in any phase |

An exception report sent with a 2xx status is recognized by its complete shape:

| Shape | Members or root element |
|-------|-------------------------|
| WMS, WFS 1.0 | `ServiceExceptionReport` |
| OWS (WFS, WCS, WMTS) | `ExceptionReport` |
| OWS report as JSON | `version` and `exceptions` |
| GeoServices | `error` with a `code` or `message` |
| OGC API | `code` and `description` |
| HTTP problem document (RFC 7807, RFC 9457) | `type`, `title`, `status`, `detail` and `instance`, with at least a `title` or `detail` |

A JSON report has no other member. An XML report is the root element and ends the document. Its size does not
matter, so a long stack trace stays an explicit error. A body
that also carries features, IDs, a count or any other member claims success, so it is a wrong answer.
When the class is unclear, the response is a wrong answer.

**What a standard track checks.** The checks on every response are the ones that can count wrong answers. The
checks on samples run after the measurement or reject the evidence.

| Tracks | Every response | Samples |
|--------|----------------|---------|
| OGC API Features and WFS searches | Count, totals, distinct IDs, bounds or filter, and complete attributes | None |
| `wms-getfeatureinfo`, `geoservices-identify` | The returned features against the fixture, as described below | None |
| `geoservices-query` | JSON, and at least one feature with a point inside the requested bounds, or at least one feature if no geometry was requested | None |
| Maps (`wms-getmap`, `wms-reprojection`, `wms-filtered`, `geoservices-export`) | Status, content type, image signature, minimum size and image dimensions | The pixels of the first three responses and of every 256th, checked by the full suite |
| Tiles (`wmts`, `mvt-tiles`) | Status, content type, signature and size | The content of the sampled tiles, checked by the full suite |

The scripts of the other tracks in `src/tests/` state their own checks.

**Map lookups must return the right features.** Both servers search three pixels around the requested position.
Each rounds the position and the edge of that search its own way, and a search may cover a circle or a square. The
pinned fixture therefore gives one oracle for both: features within a true distance of two pixels are required, and
features more than four pixels away on either axis are wrong. Every response
of `wms-getfeatureinfo` and of the WMS campaigns must hold distinct features from the allowed set, at most ten, and
every required feature unless it reached that limit.
`geoservices-identify` follows the same rule with its own tolerance of two, three or five pixels and no limit.
The servers are not compared with each other: no order is requested, so at the limit both can be right with different features.
WMS campaigns also record the features of each preflight lookup. Each timed response must return the same set, or ten
allowed features if the preflight reached the limit.

Every timed lookup has something to find. Its position lies within half a pixel, on each axis, of a fixture feature
near one of the five cities, so at least one feature is required and an empty answer is wrong. The view sizes are
fixed, the choice is seeded, and every server receives the same requests. The report lists the share of correct
answers without a feature for each row. A row with any is `diagnostic` in the loss ledger.

The oracle needs the pinned fixture (`GEOBENCH_POINT_FIXTURE_SHA256`) and covers Honua and GeoServer. Without the
fixture, and for QGIS, a lookup only has to be a well-formed collection. The report then says `features not checked`,
the ledger lists the rows as `diagnostic`, and the publisher refuses a run without the pin. The runner gives every
GeoServer container the two options for its three-pixel search and refuses any other value for them.

**A server that ignores the identify tolerance does not support the track.** Before the load, each server that runs
`geoservices-identify` on the pinned fixture answers three requests: one at an isolated feature, and two at 1.5 pixels
from it with a tolerance of zero and of five pixels. If it finds the feature at its own position and the two other
answers are identical and lack the feature, the server ignores the tolerance. The runner records the answers in
`<server>-identify-tolerance.json`, skips the track for that server and continues with the rest of the campaign.
The probe uses the address of the timed requests, so `GEOSERVER_GSR_URL`, if set, must also be reachable from the host.
The report and the ledger list the track as unsupported, because the five-pixel tolerance did not find the feature 1.5
pixels away. The other server's rows have no comparison
and are not wins. The rule applies to every server alike. Any other answer leaves the track supported, and a wrong
answer during the load is then a wrong answer.

**Feature campaigns validate one response in 100 in full.** Before each phase, the preflight validates the
answer to every request in full and records its size and its start: the opening brace and the name of the
first member, with the value if that member is `type`. Sizes are UTF-8 bytes. Every other response is compared with the record of
its own request:

- Checked on every response: status, content encoding, content type, `Content-Crs` if present, at least 90% of
  the recorded size less 64 bytes and never under half of it, at most 110% of the recorded size plus 64 bytes,
  a byte-for-byte equal start, and a closing brace at the end.
- Not checked on these responses: whether the JSON parses, and every value after the first member, such as
  features, IDs, order, geometry and counts. Within the size limits, these faults are therefore not detected:
  a few missing, extra or wrong features, a body that ends early at an inner brace, and an error object
  appended after the answer. Only the full sample finds them. The size need not be equal, because an answer
  can carry a timestamp or another value of varying length. The limits are the same for both servers.

A response that fails one of these checks is classified in full by the rules above: an explicit error if it is
a complete exception report, otherwise a wrong answer. WMS campaigns compare every map with the digest of its
validated preflight image, and check the features of every lookup against the fixture.

A redirect is an explicit error, because no client follows one. A request to a standard track other than
raster that takes more than 25 seconds is an explicit error for whichever server it happens to. The timeout ends
every request before the 30-second drain does. Raster tracks use their configured timeout, and feature
campaigns use 30 seconds with a 35-second drain.

The budget is `MAX_EXPLICIT_ERROR_RATE` in `scripts/error_budget.py`. It is the same number for every
server, track and client count, with no override.

- A rate of exactly 0.1% is within the budget. The rate covers each run, each server and each row on its own.
- A row with fewer than 1,000 requests has no tolerance in practice. One error in 271 requests is 0.37%.
- A request belongs to the window in which it started, wherever it ended. An error during the drain
  counts toward the budget if its request started in the measurement. Explicit errors during warmup do not.
  The later requests of a write sequence belong to the window of its first request.
- A row within the budget is scored on its successes. Reports, the loss ledger and publications show the
  count, the requests and the rate for each server when any server had an explicit error. The report also
  lists the bounded values described below.
- A server over the budget fails its own cell, which keeps its error count, requests and rate. The other
  servers keep their measurements. Each comparison with the failed cell is `invalid` and names the
  `responsible` server, or both. It never counts as a lead. A third server has no effect on the
  comparison between the other two.
- A report accounts for every scheduled row of every server as scored, failed or unsupported with a reason, and
  covers exactly the scheduled number of runs. The ledger and publication refuse any other report. Each row lists
  its `score_by_run`: requests, duration, rate, percentiles, mean and longest latency. From these and the counts
  both recompute the failures, the medians, the error rate and the bound, and refuse a report that differs. They
  also refuse a mean above the longest latency, and more successful time than the clients had in the window and
  its drain. The time limit applies to tracks that record their client count.
- A publication of standard tracks packages the k6 summaries of every run in `k6-summaries.json`. The publisher
  compares them with the raw files and derives every row, percentile and failed cell of the report from them again.
  It cannot check a percentile against single requests, because k6 does not keep them.
- A feature report must show the rows and medians of its attempts. For each scored repetition the publisher
  requires no wrong answer or failure, ordered percentiles, and a throughput equal to the successes divided by the
  window. It recomputes the paired ratios. It recomputes the bounded throughput from the stored latency sum and
  longest latency. A bounded percentile can only be limited by its rank there. Replaying the samples recomputes it exactly.
- A packaged loss ledger must contain the published run. The publisher compares the servers of its report again,
  requires identical rows, and counts the summary totals again. The ledger must use Honua as its baseline, every
  other server of the report as a competitor, and the near-tie threshold of 0.02. It cannot check the rows of other reports.
- The publisher renders `report.md` and `loss-ledger.md` again from their JSON files and refuses any difference.
- A row that both servers scored is always compared. A failed request of the shape audit cannot replace it.
- A comparison never resumes. If it is interrupted, every server is measured again in a new directory. The runner
  refuses a directory that already holds measurements when it selects several servers or another server.
  GeoServer runs always need a new directory, because the logging evidence covers one container.
- `RESUME_EXISTING=1` continues an interrupted run of one other server. A run that may hold a wrong answer is not measured
  again: its files stay, and the campaign stays invalid and names the run. This includes every run without a k6 summary,
  since nothing then shows what it had answered. A run that was cut short and whose summary counts no wrong answer is
  measured again. Its files move to `superseded/`, and the report, the ledger and the publication list it with its
  reasons under `superseded_runs`.
- A rerun does not erase a failure. `--dedupe latest` scores the newest report and lists the older failures
  under `superseded_invalid_rows`, counted by responsible server.
- Every summary shows the number of invalid rows by responsible server beside the wins and losses, so
  a server cannot hide a loss by failing.
- The semantic checks before the load tolerate no failure of any kind.

**Fast errors can raise a score.** Under closed-loop load a client sends its next request as soon as a
refusal arrives. If a fraction `f` of requests fails and an error takes `r` times as long as a success,
successes arrive at about `(1 - f) / (1 - f + f × r)` of the rate without errors. An error that takes as
long as a success costs its full share, and an instant refusal costs almost nothing. If the refused
requests would have been the slowest ones, or if refusing them relieves the server, the rate and the
percentiles of the successes even improve. Every row with explicit errors therefore has an `error_bound`
(`scripts/error_bound.py`), which charges each error the longest latency observed in the row. A request that
never completed counts as long as its timeout. The workloads of one `concurrent` level share a pool of clients,
so an error in one leaves time for the others. Each workload row is therefore charged with all errors of its
level and the longest latency of the level, and lists them as `level_errors`. The requests of a `mixed`
feature scenario form a single row, and the readers and writers of `mixed-read-write` have separate clients.

- Rate: multiplied by `successful time / (successful time + errors × longest latency)`.
- Percentiles: recomputed with each error as a response of the longest latency. Feature campaigns use
  the samples. Standard tracks interpolate between the exported percentiles, which is an estimate.

If the clients of the leading server had errors and its bounded value no longer beats the plain value of the
other server by more than the 2% near-tie threshold, the lead is withheld as `within-error-bound`. The rule is
the same for every server. The tables of `report.md` mark such a value, and print `failed` with the count and
rate in a failed cell.

Throughput is a count divided by the scheduled window. Standard tracks other than raster count each
success that started in the window. Raster tracks and feature campaigns count successes that also ended
in it. Both servers always follow the same rule in a row. Counting successes that end in the drain favors the
slower server: each client can add one response after the window, which raises the rate by up to about its
latency divided by the window. At 1 second per response and a 120-second window that is about 0.8%.

k6 must exit with code 0. Code 99 means a wrong answer or a data leak, and any other code means that the
run was cut short. The runner stores the code beside each summary in `k6-status/`. Resume, the report
and publication refuse a result without it.

A wrong answer invalidates the whole run or campaign attempt. Missing or inconsistent error
counts do the same. Some paths are stricter. A feature campaign window rejects a request that
never completed. Paired GeoTIFF campaigns withhold the product for any failed request. The full suite keeps a standard-track run with a failed cell. One failed run
of the five withholds that comparison, names the `responsible` server and keeps the median of the other server.
The paired map and tile checks need every sampled response. Explicit errors are subtracted from the expected
totals of a tile track, so an error elsewhere has no effect on them. If an explicit error took the place of a sample,
the suite records that scenario as `invalid` with the server that had the error. The other scenarios of the
track stand. An absent sample is excused only up to the number of explicit errors in the same scenario, or in the warmup
for a warmup sample. Any other absent sample, wrong pixels, a changed tile, a cache tier contradiction or a malformed record
rejects the evidence. A calibration trial over the budget is recorded with its server and withholds the tracks that
depend on it. Evidence from before this rule has no error classes and keeps its zero tolerance on replay. It cannot
be published, and neither can evidence that was scored under another budget.

Honua application rate limiting is disabled in the isolated capacity benchmark. It is disclosed
separately from database admission, which remains bounded.

### Response Shape Audit

Every server run also captures a lightweight response-shape audit before the timed load starts.
This audit is not part of the benchmark result. It records:

- HTTP status
- `Content-Type`
- response byte count
- body hash
- compact shape notes for JSON and image responses

The audit exists to make protocol comparisons publishable and to catch accidental response
shape drift without exposing raw payloads.

For WCS and COG export, the audit samples each selected window size at a fixed location shared
by both products. It reads the actual PNG or TIFF header and checks the requested format and
dimensions. If the audit Python environment includes Rasterio, it also records each band's
data type, color interpretation, nodata value, decoded pixel hash and validity-mask hash.
Different compression can produce identical samples. A header-only match or a window filled
entirely with nodata receives a partial verdict. A single sampled location covers only that
window, while the timed workload exercises the seeded request distribution.

The generated report also includes a payload comparability summary. It distinguishes metadata-only
differences from core payload drift such as feature count changes, geometry-type changes, or
property-schema changes. This still does not replace full semantic validation or production
telemetry; it is a harness-local guardrail.

## Protocol Matrix

GeoBench separates protocol families into **primary common**, **secondary standards**, and
**supplemental native** tracks. Results from different tracks are never merged into a single
"winner" chart.

### Primary Common Track

These are the first charts to publish because they exercise equivalent capabilities across all
servers on broadly comparable surfaces.

| Family | Operation | Honua | GeoServer | QGIS | Publish Tier | Notes |
|--------|-----------|-------|-----------|------|--------------|-------|
| Feature | OGC API Features `items` read | Yes | Yes | Yes | Primary | Main apples-to-apples feature read surface |
| Feature | OGC API-equivalent attribute filtering | Yes | Yes | Yes | Primary | QGIS may require WFS Filter Encoding internally for fair equivalent filters |
| Feature | OGC API-equivalent bbox filtering | Yes | Yes | Yes | Primary | Same response limit and validation policy |
| Feature | Mixed feature workload | Yes | Yes | Yes | Primary | Must be composed only of request types that validate equivalently |
| Raster | WMS `GetMap` | Yes | Yes | Yes | Primary | First common raster track; baseline non-tile-cached render row |
| Raster | WMS `GetMap` reprojection | Yes | Yes | Yes | Secondary | Same deterministic views as the base WMS row, requested in `EPSG:3857` |
| Raster | WMS `GetFeatureInfo` | Yes | Yes | Yes | Secondary | Useful, but more sensitive to styling and hit-testing nuances |

### Secondary Standards Track

These are standards-based, but version and implementation differences can make the comparisons
messier than the primary track. They should be published separately with explicit caveats.

| Family | Operation | Honua | GeoServer | QGIS | Publish Tier | Notes |
|--------|-----------|-------|-----------|------|--------------|-------|
| Feature | WFS `GetFeature` | Yes | Yes | Yes | Secondary | WFS version support differs across servers |
| Feature | WFS filtered queries | Yes | Yes | Pending | Secondary | Current harness uses the shared Honua/GeoServer WFS 2.0 + FES 2.0 profile; QGIS needs a separate 1.1-equivalent row |
| Feature | WMS GetMap with OGC `FILTER` | Yes | Yes | No | Secondary | Deterministic equality/range/like filter patterns on raster rendering |
| Raster/Tiles | WMTS tile fetch | Yes | Yes | No | Secondary | Honua renders on demand. GeoServer can serve repeated tiles through GeoWebCache. Report native behavior separately. |
| Raster | WCS coverage access | Yes | Yes | No | Experimental | Honua WCS 1.0 and GeoServer WCS 2.0.1 serve the same checksummed GeoTIFF. Paired timings require matching decoded grids, samples and masks for the measured window. |

### Supplemental Native Track

These are useful for product evaluation but are not vendor-neutral standards comparisons. They
must be reported in separate charts.

| Family | Operation | Honua | GeoServer | QGIS | Publish Tier | Notes |
|--------|-----------|-------|-----------|------|--------------|-------|
| Feature | GeoServices REST `FeatureServer/query` | Yes | With GSR extension | No | Supplemental | GeoBench v1 limits this track to spatial bbox queries |
| Feature | GeoServices REST query diagnostics | Yes | With GSR extension | No | Diagnostic | For optimization work only: concurrency and payload-shape isolates on medium/large bbox reads |
| Raster | GeoServices REST `MapServer/export` | Yes | With GSR | No | Supplemental | Requires a compatible GeoServer GSR build and verified output. |
| Raster/Identify | GeoServices REST `MapServer/identify` | Yes | With GSR extension | No | Supplemental | Added as a supplemental native benchmark row |

### Out of Cross-Server Scope

These are valid product capabilities, but they are not common enough across the tested servers
to belong in GeoBench's cross-server matrix.

| Capability | Honua | GeoServer | QGIS | Status |
|-----------|-------|-----------|------|--------|
| OData | Yes | No | No | Out of scope |
| gRPC runtime | Yes | No | No | Out of scope |
| MCP / agent tools | Yes | No | No | Out of scope |

### Version / Packaging Notes

- **WFS support is not uniform**:
  - Honua local benchmark image currently exposes **WFS 2.0.0**
  - GeoServer supports **WFS 1.0.0 / 1.1.0 / 2.0.0**
  - QGIS Server local benchmark image exposes **WFS 1.1.0**
- **WFS filtered queries currently use the shared WFS 2.0 + FES 2.0 profile**
  exposed by Honua and GeoServer. QGIS filtered WFS coverage needs a separate
  equivalent 1.1 profile and is not part of the current row.
- **GeoServices REST on GeoServer** is not part of the stock image. It requires the
  **GSR community extension** and a matching GeoServer nightly build, so it should be treated
  as a separate packaging tier.
- **`unsupported` has the same meaning for either server**: it demonstrably does not honor a
  parameter that the other server demonstrably honors on the same request. The harness author also
  builds Honua, so the verifier applies a stricter rule to Honua. It records ignored page and order
  parameters only for GeoServer. The same behavior from Honua is `invalid`, and any Honua failure in
  the attempt withholds every GeoServer gap claim from that campaign.
- **GeoServer GSR support is partial**:
  - `FeatureServer/query` is suitable for supplemental native benchmarking. It applies `where` filters and envelope
    windows, but GeoServer 3.0.3 ignores `resultRecordCount`, `resultOffset` and `orderByFields`,
    and returns every matching row with HTTP 200
  - `MapServer/export` returned PNGs on the tested 3.0.3-SNAPSHOT GSR build. Verify it on each build.
- **WMTS and tile-based benchmarks** require an explicit cache policy. Cache-on and cache-off
  results answer different questions and should not be conflated.
- **Cache role equivalence matters more than cache brand**: Redis vs GeoWebCache vs MinIO is not
  the right comparison axis. The right question is whether each server is using an equivalent
  cache function: tile cache, query/result cache, metadata cache, or object/blob cache.
- **Local cache backends are not cloud telemetry**: a local Redis sidecar, filesystem cache, or
  GeoWebCache blobstore is useful for a harness-local cache-assisted track, but it does not model
  CDN behavior, object-store latency, or managed cloud cache failure modes.

### Reporting Rule

GeoBench reports protocols in separate families:

1. **Common standards, feature**
2. **Common standards, raster**
3. **Secondary standards**
4. **Supplemental native protocols**

No overall "fastest server" claim is valid across mixed protocol families.
No overall claim is valid across mixed cache tiers either. A `Warm Tile Cache` row and a
`Baseline` render row answer different questions and must remain in separate charts.

Response-shape audits are reported separately from performance tables and should be treated as
supporting evidence, not benchmark results.

## Database Admission And Pool Profiles

Database admission is part of the benchmark profile, not an implementation detail. Publishable
results must report the active-query cap and connection pool settings used for each server.

The recommended baseline posture is bounded fixed admission:

- Prefer a declared fixed active-query cap before increasing database connection pools.
- Keep active-query caps and pool sizes aligned unless a named experiment proves that extra idle
  connections improve behavior without raising database pressure.
- Tune against p95/p99 and workload breakdowns, not only aggregate throughput.
- For multi-node scenarios, define the shared database budget first and divide it across nodes.
  Per-node caps must not accidentally multiply beyond what PostGIS can sustain.
- Keep adaptive-admission rows separate from fixed-cap rows. Adaptive mode is publishable only as a
  named profile with its min, max, initial target, update interval, and telemetry reported.
- Treat Redis-coordinated admission as a research track until multi-node tests show that local
  fixed or adaptive caps are insufficient.

This keeps cache behavior, pool sizing, and adaptive control from being blended into one
unexplainable performance number.

## System Cards

Every new result set includes a copied machine-readable system card per selected server under
`results/<timestamp>/system-cards/`, plus `benchmark-metadata.json` with exact per-run settings.
Together they document:

- Server name, version, Docker image
- Runtime (JVM, .NET, C++)
- Resource limits (CPU, memory)
- Configuration tier
- Connection pool settings
- Adaptive admission settings, when exposed by the benchmark profile
- OGC API Features conformance classes
- CQL2 support level
- Any server-specific notes

Without system cards and run metadata, results are not considered publishable.

Publication approval is an explicit operator decision recorded against exact
reviewed bytes. New curated records use published/<run-id>/; unapproved raw
runs stay ignored under results/<run-id>/. Follow the
[approval and promotion contract](published/README.md) to bind selected reports,
audits, run metadata and copied system cards to the reviewer/reference, original
harness commit and SHA256s. Feature campaigns use their manifest/report metadata
and must also pass their existing comparison publication gates.

Promotion is packaging after approval, not scientific approval or an automatic
runner step. It never changes a diagnostic or failed campaign into publication
evidence. It preserves raw samples and harness snapshots; retain or separately
archive those for inspection/recalculation before any explicitly requested raw
cleanup. Historical tracked baselines/releases retain their existing contracts.

## Known Limitations

- **Docker resource limits are soft** (cgroups v2). Bare-metal results may differ.
- **Dedicated PostGIS instances**: Each server gets its own PostGIS with identical data. Database shared buffers warm independently per server. Host-level CPU/memory is the only shared resource.
- **Local Docker is not the cloud**: these numbers are useful for reproducible local comparison, not
  for claiming exact production behavior under managed load balancers, remote caches, or cloud
  storage layers.
- **CQL2 / filter support varies**: QGIS Server may require WFS Filter Encoding instead of native OGC API `filter=` semantics for fair equivalent filter tests.
- **WFS filtered coverage is intentionally partial**: the current harness benchmarks the common Honua/GeoServer WFS 2.0 FES profile only.
- **Response size cap**: `limit=100` per request. Servers with faster JSON serialization benefit — this is intentional (serialization is part of server performance).
- **Raster benchmarks must control styling**: default symbology, labels, antialiasing, and transparency can materially change render cost and output bytes.
- **Raster results must be reported separately** from feature results until style parity is pinned and documented.
- **Payload audits are heuristic**: they surface shape drift and metadata differences, but they are
  not a substitute for deep payload equivalence proofs or cloud-side tracing.
- **No write/edit operation benchmarks** in v1.

## Reproducibility

```bash
# Generate dataset
python3 data/small/generate.py

# Start stack and run benchmarks
docker compose up -d
./scripts/run-benchmark.sh
```

Results directory contains all JSON metrics, copied system cards, run metadata, and the generated
report.


## Source-backed feature campaign contract (v1)

The [feature campaign guide](docs/feature-campaigns.md) specifies the current
publication contract for the initial 100K-point dataset. Diagnostic campaigns
use three repetitions with 30-second warmup and measurement. Comparisons use
five paired repetitions with 180-second warmup and 120-second measurement,
plus explicit drain, and alternate server order from a recorded seed. This
contract supersedes earlier feature timing and shape-only validity rules in
this document. WFS, maps, tiles, larger datasets and line/polygon workloads
remain separate follow-on work. JIT and memory-leak investigations remain
separate diagnostic profiles.

No overall percentile may be derived from marginal k6 summaries. Use actual,
nonduplicated samples for a combined distribution, or report per-scenario
percentiles only. Report medians and ranges of repetition statistics explicitly
as repetition summaries, never as the percentile of a merged distribution.
