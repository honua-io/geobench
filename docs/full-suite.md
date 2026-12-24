# Honua Server and GeoServer on AWS

We have evidence for all 188 planned cases in the December 2026 comparison.
Some cases did not qualify for a speed comparison. The results and exclusions
are under review. The [earlier pilot](ogc-features-comparison.md) tested four
searches at a single load. Its timings are excluded from this campaign.

## What we test

A row represents one task at one client count. The [plan](../config/full-suite.json)
defines 188 rows across the two servers. These include repeated requests, searches
that change on every request, rendering and data downloads. They answer different
questions, so the report keeps them separate.

| Group | Rows | Simultaneous clients | Repetitions per server |
| --- | ---: | --- | ---: |
| [Standard tests](standard-campaign.md) including WFS, tiles and GeoServices REST | 52 | 10 for individual tasks and 1, 10, 50, 100 for mixed searches | 5 |
| OGC API Features on points and complex features | 30 | 10 for each search and 1, 10, 50, 100 for the mix | 5 |
| GeoServices REST on the same two datasets | 30 | 10 for each search and 1, 10, 50, 100 for the mix | 5 |
| WMS maps, reprojection and picking features on a map | 13 | 10 per task and 1, 10, 50, 100 for the mix | 5 |
| [WCS and GeoTIFF downloads](isolated-raster-campaign.md) | 33 | 1, 4, 16 | 5 |
| [Imagery rendered with WMS](isolated-raster-campaign.md) on fixed and moving windows | 30 | 1, 4, 16 | 6 |

This gives a maximum of 1,940 server measurements before exclusions.
The two servers take turns going first in each pair. A failed correctness
check can exclude a whole group, including some individual requests that worked.
An unsupported operation or an invalid response gets an explanation and no
speed ratio. An unfinished test leaves the report blocked.

For example, one point search takes 50 minutes of load testing. Each
server warms up for three minutes and runs for two minutes, five times.
All 15 point scenarios take 12½ hours on one pair of hosts, plus setup,
calibration, time for outstanding requests to finish and evidence checks.
Separate groups ran in parallel. The first AWS stack started at 10:15 UTC
on December 15, 2026. We confirmed deletion of the ninth stack at 04:26 UTC
on December 16. Those 18 hours and 11 minutes include setup, attempts that
failed checks, transfers and teardown. Verification continued locally.
A separate [complex OGC retry](#complex-ogc-retry) used a tenth pair of
hosts for about 5 hours and 38 minutes on December 16, including setup
and teardown.

The standard tests use the existing GeoBench workload definitions. The separate
[feature search campaigns](feature-campaigns.md) check ordered results
against PostGIS before timing. Similar tasks under different protocols, validation
rules or cache settings are never pooled. The plan lists additional diagnostic
profiles and single-server operations outside the comparison, including edits
and authorization tests.

## Test environment

We used the same EC2 configuration for all ten pairs in one availability zone
(`eu-north-1c`). Each pair runs one group at a time. Each group uses a
`c7i.4xlarge` server host with a 350 GiB encrypted gp3 root disk and a separate
`c7i.2xlarge` load generator with a 48 GiB encrypted gp3 root disk. Both run
Ubuntu 24.04.5 LTS (AMI `ami-0c493332ee719c860`), kernel `7.0.0-1021-aws`,
Docker 29.10.2 and Compose 5.8.1 with cgroup v2. The hosts reported Intel Xeon
Platinum 8488C processors with two threads per core. Requests travel over the
private network.

The application and its own PostgreSQL database each have a 4 GiB limit and
four logical CPUs. The application uses CPUs `4-5,12-13`, the database uses
`6-7,14-15` and the controller uses `0-3,8-11`. The remote generator has
eight logical CPUs. Both products use the same hardware within a pair.
The [image inventory](standard-campaign.md#image-and-extension-identity) lists
the exact image IDs, plug-ins and revisions. Honua Server uses Native AOT at
`801c51bc1600c0b9473d70ba2921773900d3bc8e`. GeoServer 3.0.2 is the stable
comparison. The standard tiles and maps group and the GeoServices REST tests
use separate GeoServer 3.0.3-SNAPSHOT builds with matching extensions.
The strict GeoServices tests use image
`67e681f4c7e6a3afd72f82eb36f3070768f121923da8488f10fad335647d10a7`.
Keep snapshot results separate from the stable release.

The bounded baseline keeps each database pool between three and six
connections. Honua admits six concurrent queries with adaptive admission
disabled. GeoServer allows six connections to the source data store.
Warmup primes each service, including the operating system and database
caches. The report labels these rows `baseline`. Repeated WMTS and vector
tile requests have their own tables marked `native_tile_delivery`. They
include each product’s [tile caching and encoding behavior](standard-campaign.md#tile-delivery).
Keep them out of any summary of rendering performance.

The small fixture has 100,000 points. The complex fixture has 600,000 parcels,
350,000 roads and 50,000 administrative boundaries. Both use seed 42. Numeric
downloads and imagery use the [same checksummed raster](isolated-raster-campaign.md#prepare-each-server-host).
The individual guides record the database, concurrency and rendering settings
and explain the response checks for each protocol.

For OGC API Features on the complex fixture, both PostgreSQL containers
use a 1 GiB shared memory ceiling (`/dev/shm`) within the 4 GiB database
limit. During a preliminary run, parallel scans exhausted Docker’s default
64 MiB ceiling for both servers at 10 concurrent clients. PostgreSQL
reported error 53100 and the mixed search warmup failed for both products.
Keep this attempt as a failed diagnostic.
The GeoServices REST preflights retain the default 64 MiB ceiling.

Both servers passed all 12 complex OGC response checks after that
change. The initial three-second smoke measurement ended before
GeoServer finished all eight distinct query types in the mixed workload. For this dataset and protocol,
the smoke test runs one diagnostic pair with 60 seconds of warmup
and 60 seconds of measurement. The full comparison still uses
180 seconds of warmup and 120 seconds of measurement per scenario.

In the first full complex OGC calibration, GeoServer passed all 12
semantic checks but exceeded the 30-second HTTP timeout on the empty
result during a subsequent pressure probe. PostgreSQL showed two to
three concurrent autovacuum workers. The evidence does not establish
the cause of the timeout. Retain this failed calibration. For the fresh
paired run, both databases run `VACUUM (ANALYZE)` on the three imported
tables before preflight. Allow ten minutes for that statement and up to
five minutes for three consecutive polls one second apart to show zero
autovacuum workers in the database. Keep `post-load.json` for every
attempt. Both servers retain normal autovacuum during measurements and
the same HTTP timeout and calibration thresholds.

The empty-result timeout recurred in the second calibration despite
the post-load maintenance. We replayed GeoServer’s prepared SQL against
a separate fresh copy of the data. When forced to use generic plans,
PostgreSQL scanned the parcel primary key for the ordered results and
the limited count. The two queries took 37.88 and 37.60 seconds. With
a B-tree on `bench_parcels (category, id)` they each finished in under
a millisecond. The automatic planner did not reproduce the slow choice
in this replay, so the plan used during the original timeout is unknown.
Keep both failed calibrations and the SQL replay as diagnostics.

For the third calibration and all subsequent complex OGC runs, both
servers get the same additional B-tree before post-load maintenance.
The runner checks the definition of `idx_bench_parcels_category_id`
and records it in `post-load.json`. No result from the previous schema
enters these comparisons. The other tracks retain their original schemas.

With the additional index, the first calibration passed the response
and observer checks. Honua’s median p95 was 2,678.52 ms with the observer
off and 2,539.03 ms on the isolated generator. The 5.49% difference
exceeded the 5% limit. Timing did not start. We repeated the whole
calibration once on the same hosts with the same harness and settings
for both servers.

The repeat passed the response and observer checks. With the observer
off, Honua handled a median of 7.267 requests per second. With a separate
generator it handled 6.917. The difference was 5.06% using unrounded rates.
Both calibrations stopped at Honua’s isolated generator check, before
GeoServer’s isolated test or any comparison runs. We withheld all 15
complex OGC comparisons. Combining the six samples per condition brings
both differences below 1%, but each calibration must pass independently.
We retained both attempts and the combined figures for review.

The full complex OGC comparison opts into `--record-invalid-windows` so a
failed request does not stop other independent scenarios. The default
runner still stops on an error. This option requires the complete paired
15-scenario schedule, separate generator, five repetitions, fresh databases,
exact counts and identity encoding. Both servers must pass the observer
and generator calibration before the first measured pair. The same 5%
limit applies to throughput and p95. Each phase repeats the 12 semantic
checks. Shared failures such as a failed preflight, pressure probe,
calibration, generator identity check or source trace invalidate the run.

The runner may continue after a fully drained k6 window whose only error
was a wrong answer. It checks the k6 exit code (99 if a response was a
wrong answer, 0 otherwise), requires
successful file transfer and checks each point stream against the
generator's SHA-256. The verifier replays warmups and measurements for
all ten server attempts. Missing or stale artifacts, dropped or cancelled
requests, unexplained exit codes and truncated streams cannot qualify.
For new OGC v2 runs, each server must also pass a full validation of each
distinct mixed request during measurement at each client level across the
five pairs. A missing check excludes that mixed client level for both servers.
Warmup and drain responses cannot fill the gap.
Any wrong answer excludes the entire scenario across both servers and all
repetitions. A rate of explicit errors above the
[error budget](../METHODOLOGY.md#error-threshold) withholds the comparison but
keeps the measurement of the other server. The review shows the failed cell and
counts these rows by responsible server. Standard tracks
follow the same rule: one failed run of the five withholds the row. The coverage index lists
these verdicts in `over_budget_benchmarks`, including single workloads of the `concurrent`
track. An explicit error in place of a required map or tile sample withholds that scenario. For a wrong answer, the reasons remain in `invalid_scenarios` and the
coverage index. The campaign can be accounted for with failed scenarios,
but is still invalid and ineligible for publication.

### Complex OGC retry

**All 15 comparisons remain withheld.** On December 16, both servers
passed the revised calibration. The retry stopped during the first of five
paired trials after 18 of 150 scheduled measurements. A required response
check timed out before GeoServer’s fourth measurement.

We used [GeoBench 2b622a1](https://github.com/honua-io/geobench/commit/2b622a199796030e2afc02e1ee73e1ff194de339)
with the same server images, data, resource limits and 5% tolerance.
For each server, we [rotated the three generator configurations](feature-campaigns.md#complex-ogc-api-features-comparison)
on each of three freshly loaded databases. Each calibration run had 180 seconds
of warmup and 120 seconds of measurement. For Honua, the largest differences
between configurations were 0.49% in throughput and 1.65% in p95 latency.
For GeoServer, they were 1.70% and 2.50%, respectively. These percentages
measure the effect of the generator setup within each server.

The following counts include requests that finished after the timer stopped.

- Honua completed 15 measurements. At 10 clients, 52 of 121 requests for
  the 1,000-parcel page returned HTTP 503 after waiting five seconds for
  database admission. In the mixed workload, 34 of 860 requests failed at
  50 clients and 1,297 of 1,863 failed at 100 clients.
- GeoServer completed three measurements. During warmup for the
  1,000-parcel page, 36 of 86 requests timed out. In the 12 checks before
  measurement, the medium road search received no first byte within
  30 seconds. The harness stopped before sending any timed requests for
  that parcel page.

We separately replayed Honua’s SQL locally on one connection with the
same data and PostGIS image. On the sixth execution of the prepared
1,000-parcel query, PostgreSQL switched to a generic plan. All ten generic
plans tested for that page wrote about 593 MiB of temporary blocks each.
All 13 custom plans avoided the disk sort. Counts and ordered results
matched across plan types for both page sizes on parcels and roads.
We did not capture plans during the timed AWS runs, so we cannot tell
whether the plan change caused the AWS failures.

### Distance searches

The complex OGC road search asks for features within 0.25 degrees of
`POINT(139.69 35.69)` in EPSG:4326. Both products receive the bounding box
`139.44,35.44,139.94,35.94` and an inclusive planar distance filter.
Honua uses `ST_Distance(geom,CAST('SRID=4326;POINT(139.69 35.69)','GEOMETRY')) <= 0.25`.
GeoServer uses `distance(geom,POINT(139.69 35.69)) <= 0.25`. Earlier probes
found that Honua interpreted the distance in metres and GeoServer rejected
the original `DWITHIN` filter. The independent PostGIS `ST_DWithin` query
still checks the complete result count and the requested ordered page.

For GeoServices REST, both servers receive a 25,000 metre road search
around the same point, with `units=esriSRUnit_Meter`. PostGIS checks
`ST_DWithin` on the two geography values. This is a separate workload
because a degree of longitude varies with latitude. The earlier probes
used decimal degrees, which the [Feature Service query specification](https://developers.arcgis.com/rest/services-reference/enterprise/query-feature-service-layer/)
does not list as a distance unit. Exclude those probes from timing and
from judgments about either server’s correctness.

On these disposable test hosts, the separate key for signing the Honua
audit log was unset. The background audit integrity check reported that
configuration as unhealthy. The check reads the cached audit status and
does not control request readiness. The workload and response checks
still apply. These runs do not measure a deployment with signed audit logs.

## Reading the point maps

The sustained WMS test uses the same 100,000 points as the searches.
GeoServer’s default GetFeatureInfo renderer returned an exception during
the first calibration. For the second attempt we used its bounding-box
lookup with a three-pixel minimum buffer, as in the
[standard maps](standard-campaign.md#rendering-and-feature-identification).
Honua allowed 100 queued operations and a 30-second wait for a render slot.

Both servers received the same map position and a limit of ten features.
In a pre-run check of the largest view, both returned ten features but
their IDs did not overlap. Honua included null geometry and GeoServer
included point geometry. No sort order was specified. Treat all map
lookups and the four mixed WMS rows as diagnostics. The mix cycles through
three map extents, two reprojections and two lookups.

For new sustained runs, the client compares each map with that server's
preflight PNG using SHA-256. The verifier regenerates the seeded points
and projects them into the requested view. It checks for missing points
and unexpected marks, allowing for symbol size and antialiasing. This
checks coverage without requiring identical styles. The standard map
tracks use the same coverage check on the first three measured responses
and then every 256th iteration starting at index 256. The filtered track
also checks the requested subset. A missing or invalid sample disqualifies
the run. For GetFeatureInfo requests, the client parses every JSON
response and rejects malformed feature collections and error or exception
responses, including those with HTTP 200. It then checks the returned
features against the [fixture](../METHODOLOGY.md#error-threshold): features
within two pixels are required and features more than four pixels away
are wrong. Each lookup of the corpus has at least one required feature,
so an empty answer is wrong. Null geometries are valid. At the limit of ten
features, both servers can be right with different features. Imagery from a raster source has separate
pixel checks.

Point symbols centered just outside a map can still be visible at its
edge. Within six pixels of the antimeridian, the verifier also looks for
points on the other side that match the request's filter. It accepts
overlap only where those points project just outside the map. All
in-view points remain required.

For each pair, the full-suite verifier checks whether one server
drew a clipped symbol where the other left the edge clear. It compares
the same sampled request numbers in the standard tracks and the measured
requests' preflight images in sustained WMS. A difference in any pair
withholds that scenario at that client level from the comparison.

The check looks for strong ink (alpha at least 225) on the outermost
pixels more than four pixels from any expected point center in the view.
It allows faint ink (alpha at least 16) within one pixel on the other
image to account for antialiasing. Overlapping symbols and faint fringes
can hide a difference. Extra samples from a faster server still undergo
the individual coverage check. Passing does not establish pixel equality.

Both servers logged individual requests during the sustained WMS test.
In the third pair, both recorded map and lookup requests at the INFO
level. Over the five pairs, the captured output per attempt ranged from
3.08 to 3.24 GB for Honua and 4.65 to 4.73 GB for GeoServer (decimal GB).
Those totals include warmups and checks. We collected the container logs
after each attempt. The totals describe output volume. We did not measure
how much reached disk or how logging affected the timings.

## Checking WMS imagery

The verifier uses Pillow and NumPy to decode the PNGs again during
review. Each server supplies a reference image for each of the five
products and the untimed edge control. The verifier checks the request
path, HTTP status, size, SHA-256 and dimensions, then recomputes the
pixel statistics from each image. It calculates the expected grayscale
values from the source raster at the output pixel centers. A valid map
is opaque and nonconstant, with every pixel within two grayscale levels
of its expected value.

For each measured run and each calibration, the verifier reconstructs
the blocks from `attempts.csv.gz`. Fixed responses and warmups must match
the size and hash of that server’s reference PNG. For a moving request,
the verifier derives the window from the repetition, client count and
request number. It checks the retained image against the pixels for that
window. It can reuse a successful pixel check in the same review only
when the product, window offset and image hash all match. It checks the
bytes in each archive even on a cache hit.

Retain `moving-bodies.bin` for every timed moving run. It contains one
copy of each distinct successful measured PNG, in order of first appearance
in the request log. The log records each length and SHA-256. Missing,
altered or extra bytes invalidate the evidence. Failed bodies are stored
separately in `failed-bodies/` and matched to the failed requests. Earlier
moving runs without a PNG archive are useful for diagnostics only and
cannot qualify for a published comparison.

To check the full private index, including both measurements and all
primary and lower-load controls, run

```bash
uv run --no-project --with numpy --with pillow python -B scripts/full_suite.py --verify "$INDEX"
```

## Qualifying numeric raster downloads

Treat each aligned product and client count as a separate comparison.
Require both servers to pass the same pixel, mask and dimension checks
before timing. During timing, check every response against that server’s
preflight TIFF SHA-256. Retain all delivery counts, errors and timings,
including those from failed requests.

A comparison needs five complete paired measurements with no response
errors for that product. Give each product its own 15-second warmup at
the requested concurrency capped at five clients. Allow 10 seconds for
pending requests to finish, run a 30-second measurement at the requested
concurrency, then allow another 10 seconds to drain before warming the
next product. Check both sets of per-product k6 counters
against the run totals and the generator receipts. When a single product
returns an incorrect TIFF or a complete XML HTTP 500 response, withhold that
product at that load. Require every non-200 response to have status 500,
k6 error code 1500, XML content type and a nonempty body before isolating
those failures by product. Reconcile the status checks with the HTTP failure
counts by product and phase. Preserve all failures in the report. A shared
warmup failure, transport problem, interrupted run, server restart,
saturated generator or unexplained discrepancy can affect other products.
Withhold the affected run whenever the evidence cannot isolate the failure.

At 16 clients, repeat each product on both four and eight generator CPUs.
Both servers must pass the same correctness gates and their median request
rate and p95 latency must each change by at most 5%. A calibration failure
withholds all client counts for that product. Keep the full diagnostic
record even when a product cannot be compared.

### Additional checks at one and four clients

After the first 16-client TIFF calibration produced errors, we added
separate generator checks for **every** eligible TIFF and map image at
both lower loads. We chose this scope before collecting those controls.
Run both servers on four and eight generator CPUs at each client count.
Use the same images, data, settings and correctness checks as at 16 clients.
Use five 30-second measurements per TIFF and six runs of 4,096 requests
per map image in each configuration. Require the same 5% limit for both
metrics on each server. Keep failures in the record at every load.

Report these checks in a separate table. A lower-load comparison requires
both a clean measurement and a passing control at that exact client count.
It cannot qualify a different load or change the primary comparison,
including when the 16-client control fails.

### Checking intermittent raster errors

Follow the [loopback probe recipe](isolated-raster-campaign.md#probe-zero-tile-cache-capacity)
on a disposable GeoServer. The probe checks every TIFF against the source
and every map against the style and window. For older captures, supply
the original ordered request manifest with `--urls` alongside `--replay`.
It checks six coverage and three map products. The separate 600-to-256
alignment error is reproducible on its own.

On the build host we used the campaign image, a 2 GiB JVM heap, a
four-CPU container with 4 GiB of memory, and separate CPUs for loopback
traffic. Each row used a fresh container. We checked the cache setting
after restart. WCS ran first, followed by WMS with the grayscale style.
Counts exclude one initial check per URL. All initial checks passed.

| Cache fraction | Clients | TIFF requests | HTTP 500 | Incorrect TIFFs with HTTP 200 | Map errors / requests |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0.0 | 16 | 16,384 | 1 | 0 | 0 / 8,192 |
| 0.0 | 1 | 2,048 | 1 | 0 | 0 / 1,024 |
| 0.5 | 16 | 8,192 | 7 | 12 | 0 / 4,096 |

Zero capacity still produced errors with one client. A separate diagnostic
with stock GeoServer 3.0.2 and the experimental JVM flags
`-XX:+UnlockExperimentalVMOptions -XX:hashCode=3` also produced errors.
Neither experiment establishes the cause. These single-server checks
cannot qualify a speed result or restore a withheld comparison.

## Reproducing the feature campaigns

Run `python3 -B scripts/full_suite.py` to expand the plan. For the standard and
raster groups use the guides linked above. For each feature campaign use a
fresh Git checkout on the server host with the pinned images already loaded.
Prepare the SSH connection to the separate generator and verify its host key.
Set the following in a private environment file outside the checkout.

* Set `HONUA_IMAGE`, `GEOSERVER_IMAGE`, `POSTGIS_IMAGE` and `K6_IMAGE` to the
  immutable images listed above. Load the same k6 image on the generator.
* Set `PRIVATE_SUT_IP` to the server's private IPv4 address, `GENERATOR_SSH`
  to `ubuntu@<generator-private-ip>` and `GENERATOR_SSH_KEY` to the absolute
  path of a mode 0600 key outside the checkout.
* Set `GEOBENCH_AWS_KMS_KEYRING_ARN` and `GEOBENCH_AWS_KMS_CONNECTION_ARN`
  to two distinct regional keys accessible to the instance profile.
* Export `GEOBENCH_APP_CPUSET=4-5,12-13`, `GEOBENCH_DB_CPUSET=6-7,14-15`,
  `GEOBENCH_GENERATOR_CPUSET=0-3,8-11` and `GEOBENCH_LOCAL_OBSERVER=1`.

On disposable hosts with the CPU layout above, this example runs the point
searches. Use a new campaign name and one of `feature-ogc-v2`, `feature-gsr`,
`feature-gsr-v2` or `feature-wms` for the other jobs.

```bash
sudo systemctl set-property --runtime docker.service AllowedCPUs=0-3,8-11
sudo systemctl set-property --runtime containerd.service AllowedCPUs=0-3,8-11
sudo systemd-run --unit=geobench-ogc --uid=ubuntu --working-directory="$PWD" \
  --property=AllowedCPUs=0-3,8-11 --property=UMask=0022 \
  /bin/bash -c 'source "$HOME/campaign.env"
    exec python3 -B scripts/paired_features.py feature-ogc --name aws-points \
      --revision 801c51bc1600c0b9473d70ba2921773900d3bc8e'
```

The first scenario mixes requests with ten clients. Calibration uses this
scenario only. Compare three samples
each with monitoring off, monitoring on and a separate generator for each
server. For both median throughput and median p95, the two local modes
must each be within 5% of the separate generator. The monitored result
must also be within 5% of the unmonitored result. Both servers must pass
calibration before timing.

The initial complex OGC runs used separate fixtures for the local and
isolated controls. The [revised tests](feature-campaigns.md#complex-ogc-api-features-comparison)
rotate the three configurations on each of three fresh fixtures per server
to reduce the effects of changing load and fixture state. They also spread
detailed response checks across the measurement window. The same 5% gate
applies independently to each server. The previous sampler
could check only the first response in a mixed window of 900 requests.
Both failed calibrations remain in the December record.

The separate generator runs each timed comparison with an eight-CPU
quota and 4 GiB of memory. The observer runs on the server host. Each
scenario warms up for 180 seconds and measures for 120 seconds. The client
uses a 30-second HTTP timeout and allows 35 seconds to finish outstanding
requests. Rates exclude requests completed after the measurement window.
The measured elapsed time includes response checks. Around 1% of timed
requests get a detailed check. Feature searches use exact counts, identity
encoding and the `automatic-bounded` Honua planner profile. Keep the full
preflight, SQL, calibration and runtime records with each campaign.

### Complex OGC database settings

The December 15–16 runs used PostgreSQL `work_mem` of 4 MiB. A
[fresh comparison](feature-campaigns.md#complex-ogc-api-features-comparison)
can use 16 MiB for both databases. This choice applies only to the 15
complex OGC API Features rows. It leaves the 4 GiB database limits and
the 5% calibration gate unchanged.

For a 16 MiB run, set the top-level field `"v2_ogc_work_mem_mib": 16`
in a new private suite index. In `feature`, use one freshly calibrated
`feature-ogc-v2` campaign for all 15 rows. Omit `feature_control` from
this index and keep the earlier controls with the original index. Do
not combine rows from the two runs. Omit the setting for a default run.

Replay checks each database's launch command and its recorded
`pg_settings.work_mem` value in KiB (4096 or 16384) for both calibration
and measurement. The review table identifies the larger setting, including
on withheld rows. Standalone publication of the 16 MiB campaign is blocked.
The full suite still requires operator review before publication.

### Checking a server that ignores page limits

New paired GeoServices REST runs check both servers in a separate
`gsr-smoke` directory before starting calibration. A failed check stops
the run. The December GeoServer extension returned all 100,000 points for
a request limited to 100 and returned the small bounding box in the wrong
order. A separate complex request returned 60,335 features for a limit of
100. Keep these rows excluded until both implementations return the
requested page in the prescribed order.

The verifier records such a request as `unsupported`, separate from
`invalid`, with a reason such as `GeoServer 3.0.3 gsr ignores
resultRecordCount` (using the installed module's version). The reason names
only the parameters that request showed were ignored. The evidence covers
the same request on both servers:

- Honua passed the full check of the expected ordered page, and its attempt
  has no failure of any kind, including the SQL trace checks.
- GeoServer returned HTTP 200 with every row the database matched, despite
  a smaller `resultRecordCount` or a nonzero `resultOffset`. For a result
  within the limit, `orderByFields` was ignored if it returned exactly the
  expected features and values in a different order.

Any other wrong page is an ordinary correctness failure and stays `invalid`.
For example, 101 rows for a limit of 100 do not show that paging was ignored.
If Honua has any failure in the attempt, the campaign makes no gap claim.
Every scenario is `invalid` and its reason includes the Honua failure.

A mixed workload is unsupported if it includes such a request. Any other
failure in the mix makes it `invalid`. An error, a response from one server
alone, a wrong set of IDs or a wrong value stays `invalid`. Receipts
collected before the preflight recorded returned IDs cannot establish an
ignored order.

For v2, both independent captures must return every match. They cover only
the captured request and the mixes that contain it. GeoServer never received
the other requests, so those are `untimed`. The reason says that a gap there
would only be inferred from the captured request.

An unsupported `ordering-desc` probe no longer excludes the whole campaign.
If the probe fails for any other reason, every scenario is still invalid.
A request that both servers passed, or that GeoServer never received after
a capture, is `untimed`. It needs its own measurements before any comparison.
The paired runner still stops before timing when either server fails the
preflight, so it cannot yet measure those requests separately.

For a standalone v2 GeoServices REST diagnostic smoke, add `--capture-gsr-page` to
`run-feature-campaign.py` with identity compression and the original corpus.
The runner saves the first requested page to disk before k6 parses it.
It stops before k6 above 32 MiB and aborts an incomplete capture above
1 GiB. Neither size proves an error in paging. The verifier checks the
complete response, URL, encoding, status, length and actual feature count.
A generator memory failure alone cannot establish a server defect. Keep
both diagnostic attempts under the same corrected request contract.
Neither contributes to timing. Check the Honua SQL trace separately from
the response. The point queries use a guarded native point projection
and request features without a separate count. The verifier checks
that projection and the associated page, source and planner settings.
The original verifier rejected the Honua traces. After correcting the
verifier, we checked the recorded hashes and replayed the point trace and
all four complex traces. All five passed the applicable SQL checks.
A valid trace cannot compensate for incorrect results from either server.

Check both implementations against the same loaded data and ordered
answers. For complex features the two independent attempts must also
agree on the reference answers. Check that both image IDs match the
images used for the standard GeoServices query. A failed ordering check
without that paired evidence excludes the associated campaign, even if a
subset of filters returned the requested page. Report the failed requests separately from the cases
that never ran.

### Checking a server that ignores the identify tolerance

Before the load, the runner probes each server with a
[position beside an isolated feature](../METHODOLOGY.md#error-threshold).
A server whose answer does not change with the tolerance is skipped for
`geoservices-identify`, and the rest of its group still runs. The verifier
derives the reason from the saved answers. It records the three identify rows
as `unsupported` only if the probe of every run of the series agrees. The
timings of the other server stay in its reports without a comparison.

## Reviewing the evidence

Archive the raw results privately, including failures and retries. Verify
the transfer hashes before releasing the hosts. Keep the plan, deployed
harness snapshots, runtime settings and original output together. The
[verifier](../scripts/full_suite.py) documents the private index format in
`--help`. Paths in it are relative to the index file.

For a new GeoServer 3.0.3 campaign, freeze a `release` object in the index
before running. Set `geoserver_version` to `3.0.3`, `geobench_commit` and
`honua_revision` to the full 40-character Git revisions, and `images` to an
object containing the actual Docker image IDs for `honua`, `geoserver`,
`postgis` and `k6`. Each ID includes `sha256:` and 64 hex digits. Set
`GEOBENCH_RETAIN_RASTER_PREFLIGHT=1` for the GeoTIFF runs. Keep the source
TIFF, its checksum, publication metadata and preflight TIFFs in the private
archive for pixel replay.

Run `python3 -B scripts/full_suite.py --verify "$INDEX" --require-release`
on the review host. This option rejects missing pins. Every index with
pins triggers the same deployment checks, including the controls and
excluded results. Older indexes without pins can still be reviewed but
cannot qualify as a verified release. Check `release_verified` in
`review.json` and compare the pins against the independently retained
deployment records. A true value means the deployment checks passed and
all planned cases are accounted for. Some may be invalid, unsupported or untimed.
The command exits with a nonzero status unless every case has valid
measurements.

The reviewer rejects duplicate JSON keys and non-finite values in the
index and metadata. For raster downloads it compares the calibration and
measurement records for the same product, request, server configuration
and generator. Imagery review requires Pillow and NumPy to check the
reference PNGs and moving images against the source. The four- and
eight-CPU controls intentionally use
different generator CPU allocations. Reusing a raw load-test file or a
block of measured imagery request times invalidates the evidence.

To check all the raw evidence once, choose a new private directory outside
the checkout. This writes the coverage check (`review.json`), per-row results
(`report.json`) and tables (`report.md`) together. If a row is unaccounted
for, the command stops before creating the directory.

```bash
python3 -B scripts/full_suite_report.py "$INDEX" --review-dir "$NEW_DIR"
```

Add `--replay-workers 5` to check five feature attempts at a time on
a machine with enough memory. The default is one. This only changes
how the archived evidence is read. The verifier still checks every
file and compares the reconstructed report with the original.
For GeoTIFF, the review also checks calibration using the original k6 p95
measurements. Both the submitted comparison and this unrounded comparison
must pass. The draft computes latency ratios within each pair before rounding
for display.

For a private progress check, run the following command on the same raw
archive index. It prints JSON to standard output and exits nonzero until
every planned comparison qualifies.

```bash
python3 -B scripts/full_suite_readiness.py "$INDEX"
```

Each planned case appears once with its client count and primary status.

- `timed` requires verified measurements and all expected pairs.
- `unsupported` identifies the server and the verified paired probe receipt
  in the index. For GeoServices PBF, the server must explicitly reject the
  requested format. The other server must return a decodable point page
  with unique IDs. Both images must match the standard GeoServices query.
  A JSON feature page, an unrelated error, or a rejection specific to one
  geometry leaves format support unresolved. For GeoServices REST pages,
  see the [paired evidence for ignored parameters](#checking-a-server-that-ignores-page-limits).
- `invalid` gives a reason for a rejected measurement, preflight or calibration.
  An unresolved archive issue also withholds all candidate timings because
  it can affect several cases. Check `issues` before attributing a failure
  to a server.
- `untimed` means that both servers passed the request, or that GeoServer
  never received it, before the campaign stopped. The reason says which.
- `missing` means no verified evidence accounts for the case.

Use `equal_work` to count the timed rows that support a direct comparison.
Rows with a `diagnostic_reason` include map lookups where the servers can
select different features, vector tiles, and WMTS tiles where the cache
tiers differ or are unknown. Feature rows from a `remembered-totals`
profile are also marked, because Honua may reuse a stored table total.
Rows with `cautions` have conflicting evidence from an extra check or
another test that used the same GeoServer request. These rows remain in
`counts.timed` for traceability. Omit both groups from speed claims.

Supplemental trials cannot replace primary measurements. This diagnostic
does not generate comparison tables or approve publication. For the
underlying verifier details, use `python3 -B scripts/full_suite.py --verify "$INDEX"`.

`accounted` requires evidence for every planned row. `complete` additionally
requires every row to qualify for a comparison. Review the per-pair range,
response times, slower workloads and exclusions before drawing conclusions.
Publication still requires [operator approval](../published/README.md) for
the exact curated files. Keep private connection data, raw logs and host
identifiers out of the public package.
