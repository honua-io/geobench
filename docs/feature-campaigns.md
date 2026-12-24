# Source-backed feature campaigns

`config/feature-corpus-v1.json` is the shared contract for the deterministic
100K-point dataset. It covers equality, numeric range, literal prefix (escaped
underscore), three bbox sizes, three page depths, legitimate empty results,
and an inclusive boundary anchored on dataset point 1. Mixed traffic repeats
a deterministic 40/30/20/10 bbox/equality/range/prefix sequence. Every request
asks for 100 features, all source fields, geometry, ascending source ID,
anonymous reads and identity compression. OGC uses CRS84; GSR uses EPSG:4326
with x/y ordering. Attribute dates are compared as instants with protocol-specific
JSON types; numeric types and all other attribute values must match exactly.
Point coordinate tolerance is 1e-7 degrees, tighter than dataset precision.

The source SQL pass creates full expected ID sequences, values and geometries.
No oracle SQL runs during timed traffic. The same pure JavaScript validator
runs on **100% of corpus and reverse-order probes** during preflight, and on a
sample of timed requests. At the default rate of 100, one request per full
block of 100 starts gets a full check. A partial final block contributes
one if it reaches the selected slot. Use `--validation-sample-rate 1` to
check every response. Every non-sampled timed response is still
checked for HTTP 200, identity `Content-Encoding`, JSON/GeoJSON `Content-Type`,
and a size, start and closing brace like those of its preflight answer. Values after the
first member are not checked on these responses, as listed under
[Error Threshold](../METHODOLOGY.md#error-threshold). The client does this while
reading the full response body in binary mode so k6's Goja JS VM does not cap
high-throughput runs. Reports use end-to-end `feature_latency` for comparisons.
OGC v2 also reports k6 HTTP request duration (`feature_http_req_duration`)
when its valid samples match the latency counts for every request type in the
same phase. This timing includes sending and receiving data. Missing or
mismatched HTTP samples suppress the optional HTTP percentiles for that window.
An older v2 report that included partial timings can therefore fail exact replay.
Missing/malformed payloads, ignored filters, duplicates, wrong order, incomplete
pages and wrong geometries fail. The OGC profile requires exact `numberMatched`; returned counts must agree with
the oracle. Count-metadata presence is also compared across products.

GeoServer baselines standardize on stable GeoServer `3.0.1` with explicit JVM
sizing (`EXTRA_JAVA_OPTS="-Xms2g -Xmx2g -XX:+UseG1GC"` inside the 4 GiB container
limit) and JDBC prepared statements enabled (`preparedStatements=true`,
`Max open prepared statements=50`) while keeping `Loose bbox=false` for exact
boundary oracle parity. The SQL diagnostic also records GeoServer's bounded
`gt_limited_` count probes (`bounded_count_probes`) in `source-query.json` when
present.

Fresh GeoServer fixtures expose the primary-key attribute and explicitly enable
OGC sorting in their WFS service metadata. The campaign verifies both persisted
settings and advertised sorting conformance, records the effective service
fingerprint, and checks it again after traffic. Reused fixtures must already
match; they are not silently reconfigured. A separate descending-ID oracle probe
runs during preflight for both products, so natural ascending database order
cannot conceal an ignored `sortby` parameter. This probe does not enter the
measured workload. Earlier campaigns without this check may contain repeated
GeoServer ignored-sort warnings and need a corrected rebaseline.

## Prepare immutable images

Use digest references for Honua, PostGIS and k6. Tags are rejected. The comparison
profile requires Honua's `honua.runtime.compilation=native-aot` label and OCI
revision. A JIT image can only produce diagnostic evidence.

Bake the matching GeoServer OGC extension before measurement:

```bash
docker build -f adapters/geoserver/Dockerfile.features \
  --build-arg BASE_IMAGE=docker.osgeo.org/geoserver@sha256:<digest> \
  -t geobench-geoserver:features .
docker image inspect geobench-geoserver:features --format '{{.Id}}'
```

Use that immutable local `sha256:...` ID as `GEOSERVER_IMAGE`, or push the image
to your registry and use its `repository@sha256:...` digest. Keep/export that
image for reproduction on another host. Build output, final image identity,
installed JAR hashes, core/plugin versions and Java version form the runtime
receipt. Downloading plugins during a campaign is disabled. Rebuilding from a
mutable plugin URL may produce a different image; it is a new profile identity,
not a valid resume of the old campaign.

Runtime receipts also retain the exact Honua planner keys defined by the shared
profile configuration, without exposing unrelated database environment values.
The runner checks the inspected keys against the selected profile before traffic
and at the final drift check. Missing, changed, duplicated or unrequested planner
options fail the attempt. Executed-SQL proof remains a separate requirement.

For diagnostic runs of Honua revisions that require an external key ring at
startup, create a private Docker network and use the matching server checkout's
test KMS helper. Keep the emulator running for the entire campaign.

```bash
docker network create geobench-feature-keyring
(umask 077; bash "$HONUA_CHECKOUT/scripts/ci/start-test-kms.sh" \
  geobench-feature-kms geobench-feature-keyring > /tmp/geobench-feature-kms.env)
```

Add `--test-kms-network geobench-feature-keyring --test-kms-env /tmp/geobench-feature-kms.env`
to the diagnostic command. The runner attaches only Honua to that network,
supplies its two disposable KMS keys and mounts private temporary storage for
the app user. The effective configuration is archived with the attempt. Once
the campaign finishes, remove the named emulator container, its network and
the temporary environment file.

For **separate community GSR evidence**, build with a compatible community
GeoServer base digest and `--build-arg COMMUNITY=gsr`, then run with
`--protocol gsr`. Both extension versions must match the core and pass the
independent full-corpus preflight. An [unsupported GSR request](full-suite.md#checking-a-server-that-ignores-page-limits) leaves a coverage
gap. Exclude the row from performance ratios and keep each protocol separate.
Community modules are [distributed separately from official releases](https://docs.geoserver.org/main/en/user/community/).

Before calibration, the paired runner saves a diagnostic under `gsr-smoke/`
using the same builds, data, server configuration and isolated generator. Both
servers must return the requested records in order, including the descending
probe and the offsets in the corpus. The diagnostic runs one short load scenario
after the full preflight and stops the campaign if either server fails. For
the v2 corpus the runner also enables [first-page capture](full-suite.md#checking-a-server-that-ignores-page-limits).
The capture sends the same Accept and encoding headers as k6 and refuses redirects.
Keep those diagnostic responses separate from measured results.

In the retained diagnostics the GeoServer `3.0.3-SNAPSHOT` community extension
returned 100,000 records for each of the three 100-record point pages and
the descending probe. Recheck a compatible build with `orderByFields`,
`resultRecordCount` and `resultOffset` before attempting a timed comparison.

GeoServer 3.0.3 ignores those three parameters on layer queries and returns
every matching row with HTTP 200. `report.json` lists each affected request
in `unsupported_requests`, with the parameters it showed were ignored, when
Honua passed the same request and its attempt in that pair has no failure.
The campaign itself stays failed and no timing starts. For a different
order within one page, the preflight records the returned IDs and repeats
the attribute and geometry checks with the order removed. A captured v2 page
is classified later by the full-suite verifier.

## Run

### Check local repeatability before optimization timing

`scripts/run-control-repeatability.py` prepares two identical Honua diagnostic
campaigns using the same immutable image, dataset, configuration and harness.
Preparation starts no stacks and sends no requests. The default selects
`bbox-small,range,page-medium`, three A/A pairs in seeded alternating order,
30-second warmup and 30-second measurement. Each of the six attempts provisions
fresh owned storage. The plan records CPU/memory budgets and, under
`scope.images`, every pinned image the campaign runs (Honua server, PostGIS
database and k6 generator) with its reference, resolved ID, repository digests
and OCI source revision/version labels (`null` when the image carries none).
`scope.traffic` counts every k6 phase per attempt and per campaign, including
the mandatory 1-second semantic preflight and 6-second pressure probe: with the
defaults, 8 phases and 187 active seconds per attempt, 48 phases and 1,122
active seconds in total, and at most 2,802 seconds including the drain
allowance on every phase. `authorization_required` states the same totals;
provisioning adds time separately.

```bash
python3 scripts/run-control-repeatability.py --output results/control-aa-v1 \
  --honua-image 'sha256:<prepared-image-id>' \
  --postgis-image 'postgis/postgis@sha256:<digest>' \
  --k6-image 'grafana/k6@sha256:<digest>'
```

Review `repeatability-plan.json`, obtain explicit approval for that specific
quiet-machine window, then execute the prepared plan:

```bash
python3 scripts/run-control-repeatability.py --output results/control-aa-v1 \
  --execute --approval-note 'Operator approved this prepared A/A window'
```

An idle-host reading never grants approval. Execution without an approval note
fails before loading the runner. Images, effective configuration, host, dataset,
workload and harness are checked again before traffic, and execution refuses a
plan whose image scope or traffic budget no longer matches the prepared
campaigns. During execution every k6 phase is metered against the approved
campaign budget; a phase that would exceed the approved phase count or active
seconds is refused before it starts. The runner shares the
feature-campaign measurement lock and refuses concurrent campaigns. There is no
automatic retry or resume: interrupted/failed attempts remain visible, remaining
attempts are explicitly not run, and another execution needs a new plan and
approval. Each stack uses the existing exact-ownership cleanup.

`repeatability-report.json` passes only when all six attempts and scenarios have
valid retained evidence and owned cleanup, matching database/response contracts,
and no warmup or measurement clock anomalies. For every selected scenario,
`max/min - 1` must be at most 5% across **all six** throughput and p95 values;
equal arm medians cannot conceal an unstable repetition. The report retains
each repetition, paired ratios, and the median/range of per-repetition
p50/p95/p99 values. It does not average percentiles into a combined distribution.
Passing this local diagnostic does not qualify observer overhead, an isolated
generator, a server optimization or publication.

```bash
export HONUA_IMAGE='ghcr.io/honua-io/honua-server@sha256:<digest>'
export GEOSERVER_IMAGE='sha256:<prepared-image-id>'
export POSTGIS_IMAGE='postgis/postgis@sha256:<digest>'
export K6_IMAGE='grafana/k6@sha256:<digest>'
python3 scripts/run-feature-campaign.py --smoke --scenarios equality
python3 scripts/run-feature-campaign.py --mode diagnostic --arrival-rates
python3 scripts/run-feature-campaign.py --mode comparison --calibration calibration.json
```

`BENCHMARK_MODE=diagnostic scripts/run-benchmark.sh` also selects this runner.
The legacy broad protocol runner remains available without `BENCHMARK_MODE`.
Diagnostics may select one product with `--servers geoserver`.
Use `--scenarios equality,bbox-small,mixed:vus:10` to select rows. Closed-loop
mixed tests use 1/10/50/100 VUs; arrival diagnostics use 10/30/60/120/240 req/s.
Arrival tests allocate at most 100 VUs and disclose dropped iterations. They do
not claim all offered load was achieved. `--smoke` is always diagnostic and uses
one repetition. OGC v2 uses 60 seconds each for warmup and measurement. Other
profiles use two seconds of warmup and three seconds of measurement.

At the default 1-in-100 validation rate, OGC v2 `mixed:vus:N` smoke runs check
the weighted request starts and scheduled full checks in both phases, including
responses that finish during drain. Each phase in `report.json` records successful
in-phase checks by request in `full_validation_counts`. The `missing_full_validation`
list names requests without such a check. A short smoke can have gaps even when
sampling follows the schedule. Comparison runs retain their separate coverage rules.

Diagnostic defaults are three repetitions, 30-second warmup and 30-second
measurement per scenario. Comparison defaults are five paired repetitions,
180-second warmup and 120-second measurement. `--seed` records the initial
server order, reversed on every subsequent pair. Each server/repetition gets
fresh private PostGIS storage, network and ephemeral loopback port. Both server
and DB have 4 CPUs / 4 GiB; source pools target six connections. The load generator
defaults to 4 CPUs / 4 GiB. Normal metadata caches remain enabled. Honua exact
response caching, adaptive admission and anonymous pressure shedding are disabled. Honua uses exact
`numberMatched` to match GeoServer's count behavior. Both servers query the
source tables. When the source and catalog share a database, Honua also
materializes a snapshot when publishing each layer during setup. The
adapter skips its separate import. To assess query spills, compare changes
in PostgreSQL's temporary file counters during traffic. Cumulative totals
can include setup activity.

Current Honua images have no shell, so the harness probes readiness with the
image's own `/app/honua-healthcheck --ready` and reads the server's `/proc` files
through a throwaway helper container that joins its PID namespace as the same user.
Production startup needs operation key-ring protection; the compose file supplies a
disposable secret (`HONUA_KEYRING_SECRET` overrides it; the effective compose,
including this value, is recorded in `campaign.json`, so never use a real secret).
The feature, standard and cold-start runners generate a disposable Honua audit
chain key per fresh database. The key is passed to Compose when creating the
server container and stays out of campaign manifests and runtime receipts.
Diagnostic fixture reuse keeps the original container. Cold starts reuse the
same key for all cycles and remove their isolated Compose project on exit.
The first request must return HTTP 200 and a nonempty collection list from
`/ogc/features/collections?f=json`. Failed requests invalidate the measurement.
For manual Compose runs, supply
`GEOBENCH_AUDIT_CHAIN_KEY` (32 random bytes encoded as Base64) for that database.
Images older than the shipped healthcheck probe are no longer supported. On hosts where CI hooks kill
processes by UID (for example UID 1001), set `HONUA_CONTAINER_USER` to another
`uid:gid`; the default is the image's own `1001:1001`.

Honua's test-schema headers are disabled (`HONUA_TEST_SCHEMA_HEADERS=false`).
Each attempt already owns an isolated database, and workloads do not send
per-request schema overrides. This retains the shipping connection reset policy;
turning test-schema isolation on adds resets of pooled catalog connections.
Runtime receipts record the flag and reject missing, conflicting or enabled
values before and after traffic. Older campaigns retain their original
configuration and results; this change requires a new fingerprint-bound campaign
and cannot be resumed into an earlier test-schema-enabled run.

A persistent coordinator container on Docker Desktop can use
`--control-host host.docker.internal` to reach the private published ports for
provisioning and configuration checks. The default is `localhost`. The manifest
records this address and binds it to resume/calibration; measured k6 requests
continue to use each product's private Compose-network address. This option does
not enable host networking or change the server/database/generator budgets.
The container-coordinator option explicitly adds `host.docker.internal` to
Honua's allowed-host list for provisioning; host validation remains enabled, and
the effective list is captured in runtime receipts.

Use `--generator-cpus 8` in a new diagnostic campaign to investigate generator
headroom. The option accepts positive integers and applies the same k6 CPU budget
to both products; server/database CPU, memory and source-connection limits remain
unchanged, and k6 memory remains 4 GiB. The manifest and reports record the separate
generator budget, and nondefault profile names include `generator-8cpu`. Effective
limits are checked before and after traffic. Changed budgets invalidate the resume
and calibration binding. Observer CPU warnings use inspected per-container quotas,
so 400% CPU is saturation for a four-core server but not an eight-core generator.

An enlarged local generator is a separate diagnostic configuration. It does not
prove unlimited generator capacity or replace isolated-generator and observer
calibration for publication. Compare the same server image/workload under each
generator budget and retain every repetition. Do not change a running campaign's
budget or combine rows across generator configurations.

Every profile sets `Database__ReuseTableTotals=false`, so Honua never answers an
unfiltered exact total from a value remembered on the database session. The
exceptions are `remembered-totals` and `automatic-bounded-remembered-totals`,
which set it to `true` and otherwise match `baseline` and `automatic-bounded`.
Their reports carry `cache_tier: cache_assisted` and a reason on every row. Never
list those rows as baseline results or wins.

The default `--honua-profile baseline` explicitly disables Honua's serial-read
and serial-count options. Each explicitly tuned profile disables any serial
option absent from its name. These settings control the serial options even
when server defaults change.

On every profile, including `baseline`, supporting Honua versions can request a
custom plan for an ordered first page of line or polygon features inside a
bounding box or its exact count. The SQL diagnostic pairs each
`honua:custom-ordered-viewport` query with the immediately preceding statement
on the same PostgreSQL backend. That statement requests transaction-local
`force_custom_plan` only when `plan_cache_mode` is `auto`. Older versions can
issue ordinary untagged queries. The `scoped_count_queries` and
`scoped_feature_queries` totals include these pairs. The trace alone cannot
establish whether the condition held or PostgreSQL used a custom plan.

Use `--honua-profile automatic-bounded` for a server implementing automatic
bounded planning ([server issue #5338](https://github.com/honua-io/honua-server/issues/5338)). It leaves all planner flags absent and
requires the SQL diagnostic to prove transaction-local serial feature reads and
associated exact counts on the existing point/bbox requests. An older image that
keeps database planning, an injected explicit option, missing read/count tuning,
or unexpected count-JIT suppression fails validation. This is a separate,
fingerprinted profile using the same workload and resource budgets. Keep its
results distinct from explicitly tuned profiles. Its name does not establish a
performance gain or a publication claim.

Use `--honua-profile count-jit-off` in a separate campaign to enable
`Database__DisableJitForSourceSpatialCounts=true` on a supporting Honua image
(server PR #5307). This suppresses PostgreSQL JIT only for eligible count queries;
it is independent of Honua Native AOT and does not change database-wide JIT or
parallel-worker settings. The profile name and effective environment are included
in the campaign fingerprint, preventing resume across different tuning settings.
GeoServer's configuration is identical across these campaigns. Keep the baseline and
tuned rows separate; if database JIT is already off, this option adds no JIT-removal
benefit. A supporting image and executed SQL evidence are needed to establish
that the option was actually applied.

Use `--honua-profile serial-reads` to test the existing
`Database__PreferSerialBoundedSpatialReads=true` option separately. It requests
zero parallel workers only for eligible source-backed point bbox feature reads:
first pages of 1–100 features with default ID ordering and no ambient transaction.
It does not tune counts, later pages, or custom sorting. The
`--honua-profile count-jit-off-serial-reads` profile enables both options, using
separate transaction-local settings for count and feature queries. Neither option
changes database-wide settings or Honua's Native AOT compilation mode.

Use `--honua-profile serial-counts` to enable only
`Database__PreferSerialSourceSpatialCounts=true`. The separate
`--honua-profile count-jit-off-serial-counts` profile combines that count-worker
policy with PostgreSQL JIT suppression; neither enables serial feature reads.
These profiles require a server image implementing the count option. An image
that silently ignores it fails executed-SQL preflight.

Use `--honua-profile serial-reads-counts` to combine the independent serial page
and count options, or `--honua-profile count-jit-off-serial-reads-counts` to add
count-specific PostgreSQL JIT suppression. These profiles require separate
executed evidence for feature and count batches. Worker settings before a page
query cannot substitute for count evidence, and the three-option profile must
show both count settings before the same count. The individual profiles remain
available to isolate each policy's effect; combined profiles imply no speed gain.

Serial count proof requires a transaction-local worker setting immediately
followed by the spatial count on the same backend. The combined profile requires
both settings in the same setting statement before that count. Separate JIT-only
and serial-only counts cannot establish the combined profile. Fixed count SQL
identities distinguish serial-only and combined preparation policies. Raw SQL is
revalidated when generating the report, and each profile has its own campaign
fingerprint. These options do not imply a performance improvement; measure the
production Native AOT build before drawing that conclusion.

All nine profiles have distinct configuration fingerprints. Before timed traffic,
the SQL diagnostic must show the profile's settings actually executing on the
same database backend immediately before their eligible source queries. Report
generation independently checks this raw trace. An ignored or unsupported option,
an unpaired planner setting, or missing half of the combined profile fails
validation. The optional line and polygon setting cannot satisfy required
serial or JIT checks. Measure each profile before drawing performance conclusions.

Each scenario runs warmup and measurement in separate k6 processes, with a
35-second graceful drain after each. The HTTP timeout is 30 seconds. No process
starts until its predecessor exits. Only successful, semantically valid
completions before the measurement deadline count toward throughput and latency.
The custom latency ends when the response has arrived. The client checks the response after that, outside the
latency. In a closed loop, the checks still delay the client's next request. The same checks run for every server, and their cost depends on
the size of the response. Measurement
boundaries and latency use monotonic executor progress; progress is capped at
the deadline, so late requests contribute counts, never truncated latencies.
[k6 executor progress](https://github.com/grafana/k6/blob/v0.54.0/lib/executor/constant_vus.go)
uses monotonic elapsed time. Negative wall-clock timings in k6's auxiliary HTTP metrics are disclosed as clock
anomalies and block publication. Warmup,
late completions, invalid responses, cancellations and dropped iterations are
retained separately. Explicit errors such as an HTTP 503, a timeout or an exception report may reach 0.1% of the
requests that each server started in the measurement of each repetition, including errors that end in the drain. Above
that, the server's cell in `scenarios` is `failed` and the pair is listed in `invalid_rows` with the `responsible`
server. The other server keeps its measurement, and the attempt continues with its other scenarios.
`leads_within_error_bound` lists the metrics in which the leading server's own errors could explain its lead beyond a 2% near-tie. A response outside the full sample must
have about the size, and the start and end, of its request's validated preflight answer. A
cancelled request rejects the attempt. A wrong answer in any phase still stops the
attempt. See [Error Threshold](../METHODOLOGY.md#error-threshold) for the rule. See [k6 graceful stop](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/graceful-stop/).


## Evidence and resumption

Each result directory contains the immutable campaign manifest, append-only
attempt ledger, snapshotted workloads/adapters, runtime and database receipts,
SQL source-query trace from the diagnostic pass, oracle, per-phase raw samples,
preflight receipts, five-second telemetry, and reports. SQL tracing is disabled
before warmup. No heap dumps, plans, downloads or package restores run during
measurement. Database pressure reports active queries, last-query source
sessions, background connections and parallel workers; sampling does not prove
an exact peak. Interpret these alongside server, DB, generator and host samples.

Both PostGIS instances use `track_activity_query_size=16384` (16 KiB). GeoBench
verifies the effective byte count before warmup and includes it in each database
fingerprint. The observer looks for the feature tables defined in the corpus
contract in `pg_stat_activity.query`, including the v2 parcel, road and boundary
tables. Earlier runs only matched `bench_points`. They could also miss active
queries when a long projection placed the table name beyond the first 1 KiB.

`source-query.json` summarizes executed geometry-encoding SELECTs and source
counts from the SQL trace. Feature projections must read only the corpus's
qualified source tables, including inside pagination subqueries. The trace
must include an executed single-source feature projection for every layer
requested in preflight. A count in a subquery cannot prove a second layer.
A diagnostic subset only needs coverage of its selected layers.
For v1 this is `public.bench_points`. Honua GSR can return native `pg_catalog.point`
coordinates. The verifier checks the guarded conversion, filter, ordering
and pagination SQL, including the deep-page seek. GSR page requests omit
`returnCountOnly`. For the automatic point profile, the trace must still
show transaction-local serial settings paired with spatial source reads on
the same database connection. Counts alone, parse/bind messages and SQL
literals cannot prove source-backed feature reads. An unrecognized query
shape needs a separate diagnostic review. Reporting
revalidates the raw trace against its receipt. Older artifacts without this
receipt do not satisfy the new evidence gate.

Both PostGIS services preload `auto_explain`, silent by default. The traced
preflight window turns it on next to statement logging. `source-query.json`
then records `source_plans`, the logged plans that scan `bench_points`, and
`parallel_source_plans`, the ones among them with a `Gather` or `Gather Merge`
node. `report.md` lists both per attempt. They are diagnostic: a bounded page or
count planned with parallel workers can spend more on worker startup than on the
scan, so explain it before you compare latency. Neither is a validity gate.
Receipts from traces without plans omit both keys.

Newer Honua versions can reuse an unfiltered table total remembered on the database
session (see the cache tier rules in `METHODOLOGY.md`). Every profile that keeps reuse off
rejects a statement that can read or store such a total. In the two `remembered-totals`
profiles, the validator accepts only the pinned lookup together with its `COUNT(*)` fallback on the same source table.
`count_capable_queries` counts those statements, which may each reuse a remembered total.
`source_count_queries` excludes them and counts only plain counts. `remembered_total_stores`
counts the commands that store a total after a scan. The harness logs the
OID of each source table, and each store must follow its own unfiltered count of that table on the same
database session. A second store in the same database snapshot is rejected, because the lookup before
it could have reused the first total. With reuse on, the server sends that count only as the lookup's
fallback, so the pinned lookup counts here. When exact counts are required, the trace needs at least one
plain count or one such store. It also needs a whole-table count for each request without a filter, and
for each unfiltered page in the log. Any statement that uses a custom setting, reads the settings
catalog or reads a relation with "total" in its name is rejected. The SQL is the same whether the total was remembered or scanned, and preflight
plans carry no execution counts, so the receipt cannot say how many statements scanned.
`source_plans` can likewise include a planned count that never ran. Traces without
these statements omit the keys.

Newer Honua versions may also compute an unfiltered exact total with a scan that skips the
aggregate work for most rows, using the previous total only as a starting hint for how many. Every
row is still scanned in the same statement and the total never comes from stored state, so this is
not a result cache. The validator accepts only the pinned statement, with one table throughout and a
column that has its own btree index in the generated dataset. `aggregate_skipping_count_queries`
counts these scans apart from the plain counts in `source_count_queries`, and either satisfies the
exact-count requirement. A scan that is only the fallback of a remembered total stays in
`count_capable_queries`, and `count_capable_aggregate_skipping_queries` says how many of those there
are. Before such a scan, Honua asks the planner how it would count the table. `count_plan_probes`
counts those `EXPLAIN` statements and `count_index_lookups` the catalog lookups that name the index
column. Neither reads features or counts rows. Any other `EXPLAIN` in a Honua trace is rejected.
Traces without these statements omit the keys.

For every Honua point page that returns a total, the validator pins the complete list of returned
columns. WMS lookups are the exception: it checks where their total comes from, not each column. No
Honua statement that reads a source may call a function from a schema other than `pg_catalog`.

The manifest fingerprints both the controller and Docker engine (engine ID,
kernel, CPU/memory capacity, version and cgroup settings). Engine identity and
capacity are checked again before and after traffic. Five-second `host` samples
read the engine kernel's `/proc` view through the owned database container;
`controller` samples describe the machine running Python. These can differ with
remote Docker or Docker Desktop. Container CPU/memory limits remain separate
from kernel totals. No privileged container or host mount is needed. On Docker
Desktop these samples describe its Linux kernel, not the physical Windows/macOS
host. This additional observation work must be included in calibration; older
campaigns' controller-only `host` samples cannot prove engine-host pressure.

A campaign owns unique labels and records exact resource IDs. Cleanup checks
each label before deleting an ID. It never kills unrelated k6 processes or
runs project-wide/global Docker pruning. Interrupted attempts remain visible.
`--output results/<name> --resume` requires the same workload, images, dataset,
effective configuration, host identity and harness content. It continues unscheduled attempts;
it does not replace failed attempts. Artifact hashes detect altered/missing
evidence. A retry needs a new campaign directory. Diagnostics may opt into `--reuse-fixture`: passed fixtures are stopped between
server turns, then their exact owned resource identities, configuration and
source database fingerprints are verified before reuse. Comparison mode rejects
this option. All retained fixtures are removed when the campaign ends.

Publication fails closed on missing repetitions/scenarios, semantic failures,
runtime/configuration drift, unmatched database/response fingerprints, unfair
observed DB pressure or missing calibration. The report includes every repetition,
median and range of each repetition statistic, and paired throughput/p95 ratios.
It never computes an overall winner or an average of percentiles across scenarios.
A selected-scenario campaign only supports claims about those selected rows.

## Calibration

### Complex OGC API Features comparison

On the prepared two-host deployment, run the entire 15-row job in a fresh
results directory. Use a new name and the 40-character source revision from the
Native AOT image.

```bash
python3 scripts/paired_features.py feature-ogc-v2 \
  --name "$NEW_CAMPAIGN_NAME" --revision "$HONUA_REVISION"
```

To test a larger sort allowance, append `--v2-ogc-work-mem-mib 16` to
that command and choose a fresh campaign name. The default is 4 MiB.
The option sets PostgreSQL `work_mem` on both databases for calibration
and measurement. Each sort in each worker can use this allowance. Both
database containers still have a 4 GiB limit. Check memory pressure and
temporary writes under load before interpreting a change in throughput.

The paired runner enables `--record-invalid-windows` for this job. Direct
comparison runs using `run-feature-campaign.py` with the larger allowance
also require that flag. A campaign cannot change settings on resume.
For review, follow the [suite index instructions](full-suite.md#complex-ogc-database-settings).

New OGC v2 comparisons with `--record-invalid-windows` use
`paired-slot-rotation-v1` for mixed measurements. The ten weighted slots
contain eight distinct requests. Both servers check the same starting slot
in each pair (0, 2, 4, 6, 8 across five pairs), advancing one slot per
block of 100 starts and wrapping at ten. Request order, controls, warmups
and fixed scenarios stay the same. Replay checks the schedule for every
start, including requests that finish during drain. For each client level
and server, every distinct request must pass a full check during measurement
at least once across the five pairs. Otherwise the report names the missing
checks and excludes that client level from comparison. Older receipts
retain their original sampling schedule and replay rules.

Calibration uses the `within-fixture-rotation-v1` design. The two earlier controls
ran local traffic first, then isolated traffic on fresh fixtures. That left
changes over time and fixture differences mixed in with the generator effect.
For each product, start three fresh fixtures and run all three treatments on
each fixture in the fixed order below. Only the local observer-on treatment
collects five-second telemetry.

| Repetition | First | Second | Third |
| --- | --- | --- | --- |
| 1 | Local, observer off | Local, observer on | Isolated |
| 2 | Local, observer on | Isolated | Local, observer off |
| 3 | Isolated | Local, observer off | Local, observer on |

Every treatment runs the same mixed workload with 10 clients, 180 seconds of
warmup and 120 seconds of measurement, with separate drains. The generator
fully validates one response per complete block of 100 starts, rotating through
the ten weighted slots at iterations 0, 101, 202 and so on. Replay checks the
request mix and validation counts, including requests completed during drain.

The runner keeps one shared calibration ledger and separate product receipts.
It verifies all 36 raw windows before comparison traffic. For **each** product,
the median throughput and p95 of each local treatment must be within 5% of
the isolated generator, and the observer-on medians must be within 5% of
observer-off. Any rejection stops the job. Keep that evidence and use a new
campaign name after correcting the cause. Earlier controls remain reviewable
under their original settings and cannot qualify a new comparison.

### Other feature controls

Collect the local observer half automatically from a prepared campaign:

```bash
python3 scripts/run-feature-campaign.py --mode diagnostic \
  --scenarios mixed:vus:10 --prepare-only --output results/observer-local
python3 scripts/run-observer-calibration.py --campaign results/observer-local
```

The image environment variables above are required for preparation. The collector
uses three paired repetitions per product, fresh owned fixtures, the complete
oracle and pressure preflights, and separate warmup/measurement/drain processes.
Observer-off traffic has no five-second observer; observer-on traffic uses the
normal observer. Their order alternates from the recorded seed. Raw samples,
runtime receipts, failed/interrupted attempts and cleanup receipts are retained
in a separate ledger under the prepared campaign. It does not populate or replace
comparison attempts. The JSON report shows each sample, medians and relative
throughput/p95 changes, with an explicit 5% check for each selected product/scenario.
`--scenarios` may restrict calibration to a subset of the prepared scenarios;
the report records that scope. Re-running creates a new ledger, never overwrites
an old attempt. Changed harness/host fingerprints require new preparation.
After an interrupted collector, the next run marks the prior attempt interrupted
and cleans only its labelled resource IDs before provisioning. To clean without
new traffic, including after a harness change, use
`python3 scripts/run-observer-calibration.py --campaign results/observer-local --cleanup-only`.

Diagnostic preparation uses 30s warmup/30s measurement and remains diagnostic.
Prepare with `--mode comparison` to collect the 180s/120s phases bound to a
strict campaign. Local observer evidence alone **cannot approve publication**:
an isolated-generator run is still required, and a failed 5% check requires
changing the setup and collecting new evidence. Do not copy one raw sample
between treatments or use a diagnostic receipt for a comparison binding.

The local machine is a shared development host. Publication requires an actual
separate load-generator host, plus observer-off/on measurements. Run `--prepare-only --output results/<campaign>` to create the immutable inputs
and calibration binding without starting stacks. Supply a JSON receipt bound to
the `binding` in `campaign.json`, then run the same arguments with `--resume`
and `--calibration <receipt>`:

```json
{
  "binding": "<configuration/workload/image/dataset/harness fingerprint>",
  "local_generator_identity": "<host identity>",
  "isolated_generator_identity": "<different host identity>",
  "observer_off": [{"throughput": 100, "p95": 20, "raw_points": "off-1.jsonl", "sha256": "<hash>", "measurement_seconds": 120}],
  "observer_on": [{"throughput": 100, "p95": 20, "raw_points": "on-1.jsonl", "sha256": "<hash>", "measurement_seconds": 120}],
  "isolated_generator": [{"throughput": 100, "p95": 20, "raw_points": "remote-1.jsonl", "sha256": "<hash>", "measurement_seconds": 120}]
}
```

Each array needs at least **three actual runs** (the single entries illustrate
the schema). Raw paths are relative to the receipt and are archived in the campaign.
Hashes and reported throughput/p95 must match the raw custom metrics; duplicate
artifacts cannot count as separate repetitions. All throughput and
p95 median differences, including observer-on/off, must be at most 5%. Missing
calibration or a larger difference marks the campaign unsuitable for publication;
local diagnostic results are still useful.

To provision a dedicated same-VPC load-generator VM and collect the
`isolated_generator` calibration runs (and assemble a validated
`calibration-receipt.json`), use:

```bash
scripts/provision-generator-vm.sh \
  --subnet-id <private-subnet-id> \
  --security-group-id <vpc-sg-id> \
  --key-name <ssh-key-name> \
  --ami-id <ubuntu-24.04-ami> \
  --k6-image "${K6_IMAGE}"

python3 scripts/run-isolated-generator.py \
  --campaign results/<prepared-campaign> \
  --generator-host ubuntu@<generator-private-ip> \
  --sut-host <sut-private-vpc-ip> \
  --observer-report results/<prepared-campaign>/observer-<id>-report.json
```

You can also pass `--generator-host` and `--sut-host` directly to
`scripts/run-feature-campaign.py` to drive comparison traffic from the dedicated
same-VPC generator VM. Tear down the temporary VM with
`scripts/provision-generator-vm.sh --teardown <instance-id>`.

Run verification with `python3 -m unittest discover -s tests -p 'test_*.py'`,
`ruff check scripts`, and the JavaScript/ShellCheck checks in CI.

## Expanded production workloads (`feature-corpus-v2`, raster campaigns, and operational tracks)

Beyond the 100K-point uncompressed `v1` baseline, GeoBench includes:

- **Complex geometries & 1M–5M+ row corpus** (`data/complex/generate.py` + `config/feature-corpus-v2.json`):
  Generate deterministic multi-hundred-vertex polygons (`bench_parcels`), polylines
  (`bench_roads`), and multipolygons (`bench_admin_boundaries`) with
  `python3 data/complex/generate.py --preset medium` (1M rows) or `--preset large` (5M rows),
  then run `python3 scripts/run-feature-campaign.py --corpus v2 --limit 1000 --compression gzip,br`.
  The v2 corpus exercises WKB decoding, ring-winding normalization, on-the-fly CRS
  reprojection (`EPSG:4326 <-> EPSG:3857`), and non-bbox spatial predicates
  (`polygon-intersects` and `buffer-distance`). The v2 distance check uses
  a planar radius of 0.25 degrees for OGC and a geodesic radius of 25 km
  for GeoServices REST. The manifest records the protocol-specific units
  used in both the request and the independent PostGIS check.
- **Oracle-validated WMS raster campaigns** (`--protocol wms` with `config/raster-corpus-v1.json`):
  Brings `wms-getmap`, `wms-reprojection`, and `wms-getfeatureinfo` into the paired
  campaign runner. Every map must equal its validated preflight image, and every lookup must return
  the features that the fixture allows.
- **Honua viewport count policy** (`--number-matched-policy OmitWhenExpensive`):
  Measures Honua's default viewport mode in a separately fingerprinted `-omit-count`
  profile alongside strict `--number-matched-policy Exact` cross-product parity.
- **Additional k6 workload suites**:
  `src/tests/mvt-tiles.js` (MVT vector tiles), `src/tests/geoservices-pbf.js` (`f=pbf` + `limit=1000`),
  `src/tests/cog-export.js` (native COG / ImageServer `exportImage`), `src/tests/wcs.js` and
  `src/tests/wmts.js` (now supporting both Honua and GeoServer), `src/tests/mixed-read-write.js`
  (concurrent read + `applyEdits` / OGC Part 4 Transactions), and `src/tests/rbac-rls.js`
  (authenticated RBAC/RLS + field masking verification).
Memory leaks require their own load/idle investigation.
