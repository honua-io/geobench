# Honua mixed HTTP workload, 6 December 2026

The candidate served **139.58 successful requests/s** at **77.91 ms successful p95**, compared with **37.91/s** at **601.60 ms** for the baseline, using four concurrent HTTP clients. Across the three pairs, successful throughput increased by 249.1% to 327.7% (median +254.7%) and successful p95 fell by 86.7% to 89.2% (median −87.7%). Ten of the 14 request shapes exercised the nine integrated optimizations. Both builds returned the expected representation on 1,799 of the 1,800 measured requests to those paths.

Four-point ImageServer sampling occupied all 42 slowest successful requests in each baseline block (126/126) and one of the 126 corresponding candidate requests. Its median p95 fell from 1,201.43 ms to 33.59 ms, and the database trace showed a reduction from 12 raster statements to one. All four ineligible controls also had lower successful p95 in every pair. The concurrent measurements capture the joint effect of the changes, including reduced contention for requests sharing a server. The campaign tracker records the isolated component measurements. [Honua optimization campaign](../../honua-optimization-campaign.md)

The baseline returned 3 errors in 2,520 attempts (0.12%). The candidate returned 5 in 2,520 (0.20%). All eight were HTTP 200 WMS service-exception documents reporting temporary unavailability and indicating a two-second retry. Each arm shed one nearest-time request. The baseline and candidate shed two and four default-time requests, respectively. The candidate also shed three nearest-time requests in warmup. The candidate processed a higher request rate with the same four clients. The counts provide little evidence about a change in WMS reliability. Across all attempts, median throughput was 38.04/s and 139.58/s, and p95 was 601.60 ms and 77.91 ms, for baseline and candidate respectively.

## Workload and controls

Both pinned Honua builds ran in Production mode against the same PostGIS data. Each Honua container and the PostGIS instance had a one-CPU, 1 GiB limit. The database read ceiling and connection pool maximum were six. Adaptive admission, anonymous pressure admission and exact-response caching were disabled. Each arm ran on its own at four clients with at most one request outstanding per client. The three pairs used AB, BA, AB order. The seed changed each pair, and each pair gave both arms the same sequence and client assignments.

The fixture contained 100,000 source points, 400 polygons with 513 vertices per ring and one two-band raster block. Two additional publications activated the native item and encoded polygon paths. The native JSON and conditional requests used a numeric primary key named `objectid`. The GML control used the original `id` source. The complex GeoJSON page used a managed polygon reader. The fixture selected the catalog's supported inherited primary storage binding after import to reach that reader. Its deployment prevalence is unknown. The [eligibility audit](../../../scripts/honua-performance/follow-up/mixed-http/ELIGIBILITY.md) documents this topology. WMS requested an instant between two start-time values. The control omitted TIME, and the reference requested the exact nearest date. The interval-overlap branch requires an end-time field and was outside this workload. The WFS projection on mapped polygons selected SQL NULL for geometry and skipped .NET WKB-to-GML conversion. Its source reader used the mapped query path.

Each block began with 112 warmup requests (two 14-operation cycles per client) and measured 840 requests (60 of each operation). Ten of the 14 request shapes targeted integrated changes, or 600/840 offered requests per block (71.4%). The four controls requested GML for a mapped point, FeatureServer polygons with geometry, a default-time WMS map and WFS GML with geometry. The offered share is a design parameter. A deployment-specific estimate would require traces of that deployment's requests.

Each block measured from release of the start barrier to the last response byte. Per-request latency ran from the HTTP request start to the last response byte. Throughput includes client-side response validation between requests. Successful rates and p95 include only operations that returned the expected representation. All-attempt figures include failed operations. The per-block error columns exclude warmup. The driver retried no requests.

Both revisions passed 15 preflight checks, including the exact-time WMS reference. The raster oracle checked order, coordinates and both bands. The requested-time WMS image matched the reference image and differed from the default-time image. The native item returned an identical representation and ETag, and returned an empty HTTP 304 when that ETag was presented. PBF XY pages and PNG maps matched byte for byte. JSON, GeoJSON and GML were compared as complete structured representations after removing generation timestamps. The oracle also checked projected properties, IDs, feature counts, geometry and vertex counts. Each timed request had to match its revision's status, media type and body fingerprint.

On an earlier mapped-only fixture, both revisions passed all 15 response checks. The first four-client baseline warmup returned HTTP 200 with 388 bytes of XML for a WMS request expecting a PNG. The server logged `RequestShedConcurrency` for `wms.getmap`, with both permits occupied and a two-second retry indication. The first driver stopped before recording measured requests. Subsequent source-path checks identified the two missing reader selectors, which prompted the added collections. The measured replay retained the same client count, WMS operations and render limit. It saved response errors and finished all pairs.

## Six measured blocks

| Pair | Arm | Start UTC | Elapsed (s) | Attempts/s | Successes/s | All p95 (ms) | Success p95 (ms) | Measured errors | Warmup errors |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | baseline | 05:46:55 | 21.01 | 39.98 | 39.98 | 601.60 | 601.60 | 0/840 | 0/112 |
| 1 | candidate | 05:47:17 | 6.02 | 139.58 | 139.58 | 74.12 | 74.12 | 0/840 | 1/112 |
| 2 | candidate | 05:47:23 | 5.90 | 142.47 | 141.79 | 77.91 | 77.91 | 4/840 | 1/112 |
| 2 | baseline | 05:47:33 | 25.34 | 33.15 | 33.15 | 721.79 | 721.79 | 0/840 | 0/112 |
| 3 | baseline | 05:48:02 | 22.08 | 38.04 | 37.91 | 589.00 | 592.07 | 3/840 | 0/112 |
| 3 | candidate | 05:48:25 | 6.24 | 134.62 | 134.46 | 78.10 | 78.68 | 1/840 | 1/112 |

## Successful operation latency and throughput

The latency and rate columns give the median of three blocks. Each change compares the candidate with its paired baseline. The range spans the three paired changes. The final two columns count unsuccessful measured requests across all three blocks for that endpoint.

| Operation | Baseline p95 (ms) | Candidate p95 (ms) | Median paired change | Paired p95 range | Baseline successes/s | Candidate successes/s | Baseline errors | Candidate errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| All requests | 601.60 | 77.91 | -87.7% | -89.2% to -86.7% | 37.91 | 139.58 | 3 | 5 |
| OGC native item | 64.42 | 50.10 | -22.2% | -42.7% to -17.3% | 2.72 | 9.97 | 0 | 0 |
| OGC native item, conditional | 71.21 | 46.22 | -40.0% | -42.9% to -18.7% | 2.72 | 9.97 | 0 | 0 |
| OGC complex polygon page | 79.54 | 58.42 | -23.3% | -29.8% to -23.0% | 2.72 | 9.97 | 0 | 0 |
| FeatureServer attributes | 79.67 | 52.88 | -29.4% | -35.9% to -19.8% | 2.72 | 9.97 | 0 | 0 |
| FeatureServer point PBF | 75.96 | 47.25 | -36.1% | -51.5% to -21.6% | 2.72 | 9.97 | 0 | 0 |
| ImageServer getSamples | 1201.43 | 33.59 | -96.9% | -99.1% to -96.2% | 2.72 | 9.97 | 0 | 0 |
| ImageServer identify | 282.65 | 85.64 | -69.0% | -78.1% to -66.5% | 2.72 | 9.97 | 0 | 0 |
| FeatureServer getEstimates | 208.61 | 93.70 | -55.1% | -69.2% to -53.2% | 2.72 | 9.97 | 0 | 0 |
| WMS nearest time | 107.65 | 93.60 | -15.7% | -16.1% to +0.1% | 2.67 | 9.97 | 1 | 1 |
| WFS projected attributes | 86.95 | 56.65 | -37.4% | -38.6% to -23.8% | 2.72 | 9.97 | 0 | 0 |
| OGC item GML (control) | 76.58 | 65.60 | -14.3% | -35.3% to -12.4% | 2.72 | 9.97 | 0 | 0 |
| FeatureServer geometry (control) | 83.49 | 77.76 | -6.7% | -13.3% to -1.4% | 2.72 | 9.97 | 0 | 0 |
| WMS default time (control) | 87.06 | 78.68 | -6.4% | -24.8% to -4.8% | 2.63 | 9.67 | 2 | 4 |
| WFS with geometry (control) | 89.13 | 79.25 | -10.3% | -15.2% to -4.1% | 2.72 | 9.97 | 0 | 0 |

Each operation receives one fourteenth of all attempted requests. Its successful rate is its completed operations divided by the elapsed time of the entire block. Per-operation results for each block, all-attempt latency and minimum/maximum values for every metric appear in [summary.json](summary.json).

## Request-path eligibility

| Integrated change | Offered requests per 14 | Evidence and limits | Decision |
| --- | ---: | --- | --- |
| Native OGC item snapshot | 2 | The database trace showed two feature reads per request on the baseline and one on the candidate. The additional native-CRS point publication used numeric `objectid`. Both ordinary JSON and the matching `If-None-Match` took this route. The mapped `id` point requested as GML was the control. | Retain snapshot reuse for ordinary items and conditional reads. Both shapes improved in every pair. |
| Complex encoded GeoJSON | 1 | Both builds selected `ST_AsGeoJSON` from the managed feature store, which supplied encoded geometry for eight 513-vertex rings. The request selected a single named property and checked globally assigned IDs and source name order. | Retain the encoded route. Measure the share of deployed collections that use the managed reader before projecting a fleet benefit. |
| FeatureServer attribute-only page | 1 | The candidate projected `NULL::bytea` where the baseline encoded WKB. The mapped polygon layer returned 16 records with `returnGeometry=false`. The geometry control requested the same records with `returnGeometry=true`. | Retain the geometry omission. The attribute-only request improved in every pair and all 360 responses passed. |
| FeatureServer XY PBF writer | 1 | Both traces returned WKB from the mapped point layer, which supplied a native XY PBF page. The decoder checked 128 point messages with exactly two packed ordinates each. | Retain the XY writer for eligible pages. At 128 points the wire bytes were identical and p95 fell in every pair. |
| ImageServer raster batch | 1 | Four distinct coordinates went from 12 raster statements to one batched statement. The points shared one 256 × 256 raster in its request CRS, with two expected values at each coordinate. | Retain batched sampling and prioritize workloads with multiple points on one raster. This request dominated the baseline tail. |
| ImageServer scalar identify | 1 | Both builds ran three raster statements. The candidate materialized its rendered window once for band count and values. One coordinate requested raw bands from the same raster, with no rendering rule. | Retain window reuse for native-CRS band lookup. The scalar request improved in all pairs. |
| Mapped-layer estimates | 1 | The database computed both aggregates in one statement on the candidate and two on the baseline. A single mapped polygon layer produced its expected 400-row count and extent. | Retain the combined aggregate. All measured estimates preserved count and extent, and p95 fell in every pair. |
| WMS temporal lookup | 1 | The candidate issued two geometry-free lookup queries and eliminated two count queries, reducing the six workload statements to four. A nearest-time request on the start-time field used the before/after lookups. The exact-time reference was probed separately. The control omitted the time parameter. | Retain the query reduction. The latency range crossed zero. Track XML busy responses alongside successful map latency. |
| WFS projected GML | 1 | The candidate selected SQL NULL for geometry, which also skipped WKB-to-GML conversion. A mapped polygon request selected one property and omitted GML geometry. The control included polygon geometry. Both returned eight members out of 400 matches. | Retain the geometry omission. Reuse the exact count on projected and full pages. The follow-up below verified one fewer database statement on each. |

Each trace captured the feature and raster statements for a single untimed request. Both WFS cases also executed the same exact `COUNT(*)` on the same 400 polygon rows before and after fetching the page, on both revisions. The archived `eligibility-sql.json` contains all 30 per-arm/request traces.

A follow-up reused the known exact count. After warming the mapped WFS requests on the same fixture, we captured the SQL for each request on the integrated build and the follow-up. The projected and full pages each went from three source statements to two. Both returned eight ordered features out of 400 matches. The full bodies matched after normalizing the generated WFS timestamp. The receipt includes the request paths, sizes, response hashes, SQL and both image identities. This check measured database work only. [HTTP and SQL receipt](wfs-followup-sql.json) · [Honua Server change](https://github.com/honua-io/honua-server/commit/405d5706ce09a1e9f102d68e953494d4ebeb157c)

## Reproduce and audit

The baseline was Honua `9d6b788bdbe1dc7ed14e41c03a1b43bf4eab21f4`. The candidate was `99531f8e44a309934fee865534e728f8b60ea769`. Both used framework-dependent .NET Release builds with JIT compilation. The GeoBench runner was `fb55f33` and the fixture setup was `7092eb8`. The archive includes each image ID, effective limits, dataset counts and fixture checksums. Build and run instructions are in the [paired runtime setup](../../../scripts/honua-performance/follow-up/mixed-http/SETUP.md) and [workload guide](../../../scripts/honua-performance/follow-up/mixed-http/README.md).

The [raw archive](raw.tar.gz) contains six request-level timing files, both response oracles, SQL path traces and the preliminary failure. Recompute the [published summary](summary.json) from the repository root with the following commands.

```bash
evidence=docs/evidence/honua-mixed-http-20261206
raw=$(mktemp -d)
tar -xzf "$evidence/raw.tar.gz" -C "$raw"
python3 scripts/honua-performance/follow-up/mixed-http/replay.py summarize \
  --baseline-oracle "$raw/baseline-oracle.json" \
  --candidate-oracle "$raw/candidate-oracle.json" \
  --runs "$raw"/{baseline-1,candidate-1,candidate-2,baseline-2,baseline-3,candidate-3}.json \
  --output "$raw/recomputed.json"
cmp "$raw/recomputed.json" "$evidence/summary.json"
```
