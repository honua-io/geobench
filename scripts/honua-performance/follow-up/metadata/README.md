# Warm OGC feature-page policy and connection reads

PostgreSQL executed five control statements per successful page across 294
serial, anonymous first-page requests to the source-backed collection. One read
the secure connection record, one read row-level policies, and three read
field-mask policies. All policy reads returned zero rows for this fixture. The
three-second idle control recorded zero executions of these five statements.

| 100-feature page | HTTP median / p95 (ms) | Policy + registry SQL (ms/page) | Feature SQL (ms/page) | Configuration-generation SELECTs per 98 requests |
| --- | ---: | ---: | ---: | ---: |
| Category equality | 18.000 / 39.777 | 0.2251 | 2.1423 | 4 |
| Escaped name prefix | 16.673 / 21.830 | 0.1167 | 1.6232 | 3 |
| 5° viewport | 31.916 / 61.979 | 0.1098 | 20.0637 | 4 |

SQL times are sums of PostgreSQL planning and execution divided by successful
pages, including the first request in each window. HTTP elapsed time runs from
sending headers through reading the full body, before decoding and validation.
Each HTTP percentile uses 96 requests across two windows, discarding the first
of 49 on each new client connection. Pool acquisition, socket round trips,
server-side serialization and queue time are unmeasured. The separate idle
window recorded three configuration-generation SELECTs. Background services
ran throughout, so the window totals cannot assign individual generation reads
to a specific request. The request-proportional policy counts are a candidate
for reduction. Their SQL server time alone offers little upside here.

Each 49-page window recorded 49 role-specific mask reads, 98 all-mask reads,
49 row-policy reads, 49 connection-record reads and 49 feature SELECTs.
The recorded summary includes the SQL counts and timings for each window and
the HTTP percentiles for each query shape. [Recorded HTTP summary (metadata.json)](https://github.com/honua-io/geobench/pull/60#issuecomment-7444243427)

## Where the repeated work occurs

1. The OGC query parameter adapter asks for caller-visible fields before
   validating the query. The mask source loads role-matched policies once for
   each associated service. When that yields no masked attributes for a
   non-admin caller, it fetches all field policies in scope for fail-closed
   handling. The fixture has one service and an anonymous caller. This stage
   issued two standalone commands. [OGC parameter adapter](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Protocols/OgcApi/Features/Services/OgcFeaturesQueryParameterAdapter.cs#L77) · [Caller-visible schema](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Hosting/Features/Authentication/CallerVisibleSchema.cs#L43) · [Field mask source](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Hosting/Features/Authentication/FieldMaskSource.cs#L85)
2. The feature reader resolves row- and field-level policies together. One
   Npgsql batch fetches all row policies and the same set of all scoped field
   policies. The reader evaluates the role matches and fail-closed fallback.
   PostgreSQL groups the two equivalent all-mask SELECTs under one normalized
   query ID. The four policy SELECTs therefore represent three provider
   executions here. [Reader](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Core/Core/Features/FeatureStore/Services/LayerReadSecurityResolver.cs#L75) · [Policy evaluation](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Hosting/Features/Authentication/RowLevelSecurityFilterSource.Combined.cs#L47) · [Batch](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/Authorization/PostgresRlsPolicyStore.Combined.cs#L132)
3. The provider router separately resolves the secure connection. With that
   lookup there were four control-command executions, in addition to the
   feature SELECT. Connection registry fields include provider and credential
   configuration. This trace establishes no duplicate registry read within a
   request. [Provider router](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Core/Core/Features/FeatureStore/Services/FeatureProviderQueryRouter.cs#L178) · [Connection registry](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/Security/PostgresSecureConnectionRegistry.cs#L166)

The smallest experiment would collapse the two validation queries into one
scoped read carrying the original SQL role-match predicate as a Boolean.
Validation can apply its existing attribute fallback locally. The reader would
still fetch current masks and row policies at enforcement time. This saves one
provider execution on the empty-policy fixture. Measure any extra rows
transferred on populated catalogs. A broader experiment could prefetch both
raw policy sets during validation and share them with the reader. This could
reduce three policy command executions to one. It also brings the RLS read
ahead of validation, so test error precedence on invalid filters and missing
policy tables. Neither proposal has measured HTTP or throughput effects.

Sharing raw policies requires the same request, provider, catalog/tenant and
schema, pinned resource identity, layer name and full associated service-name
set (including wildcard scope). Keep evaluated masks/row filters bound to the
correct principal, roles, claims, admin status, published ID and hidden fields.
The two existing consumers differ on legacy edge cases. Standalone role lookup
uses database lowercasing while the combined reader trims stored role names and
uses an ordinal case-insensitive set. Standalone fallback tests for usable
masked attributes while combined fallback tests for matched policies. Cover
wildcards, absent roles, whitespace and empty attributes, denied object-ID
masking, multiple services and relationships, custom providers, legacy-table
fallback and caller-owned transactions. Preserve the distinct job/no-principal
behavior. A policy update between validation and data access can currently be
observed by the second read. Specify the lifetime of an in-flight page snapshot
before moving an enforcement read earlier. Subsequent requests and live-stream
revocation checks need fresh policy state.

[Service scope](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Hosting/Features/Authentication/ReadPolicyServiceScope.cs#L14) · [Separate role lookup](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/Authorization/PostgresPolicyStoreHelpers.cs#L40) · [Combined lookup eligibility and legacy fallback](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/Authorization/PostgresRlsPolicyStore.Combined.cs#L14) · [Stream revocation](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Hosting/Features/Authentication/LiveStreamSecurityRegistry.cs#L134)

## Reproduce

Use a framework-dependent Linux publish compatible with the pinned SDK runtime,
Docker Compose v2 with `!override` support, Python 3, jq and curl. From
GeoBench, supply the path to the publish, an unused loopback HTTP port and
a fresh output directory in an existing parent. On the shared Honua development
host, prefix the command with `with-build-lock`.

```bash
scripts/honua-performance/follow-up/metadata/run.sh \
  /absolute/path/to/publish 18735 /tmp/honua-metadata-replay
```

The script creates a private Compose project, runtime and PostgreSQL volume and
publishes only the loopback HTTP port. Honua and PostgreSQL each get 1 CPU and
1 GiB. It generates 100,000 deterministic mixed points, provisions Honua using
the pinned bootstrap image, and restarts Honua with the supplied assemblies.
The fixed admission and pool ceilings are six, minimum pool three. The public
OGC read uses the default uncached profile and OmitWhenExpensive. PostgreSQL 17
uses pg_stat_statements with planning-time tracking enabled.

One persistent client per window requests 100 features from the seeded layer.
After 12 warmups per shape, the run measures equality, prefix, bbox, bbox,
prefix and equality. Every response must return status 200, the expected
ordered IDs, names and categories, and the expected point coordinates. The
probe also checks numberMatched when present. Resetting private PostgreSQL
statement statistics at each boundary separates the workload windows from the
idle control. The output directory includes raw local timings and normalized
statement text. The runner writes per-window counts, SQL times and HTTP
percentiles to `summary.json` in that output directory. Recompute them with
`python3 scripts/honua-performance/follow-up/metadata/summarize.py /path/to/output`.

To build the matching managed profile, use a clean Honua Server checkout at
`6ec1d2d83f3c0b45c46d6c8dd5cd6d4ac6e8de29` with the SDK from its
`global.json`. Run the following from the server checkout and pass the
resulting `artifacts/perf-managed` directory to the probe. Check the two
assembly hashes below when identifying a previously staged binary.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -m:4 -o artifacts/perf-managed
```

The recorded run used GeoBench `ba99b4a4ea096163e4e58d01bcaff5f9a2833981`
and the staged managed candidate `6ec1d2d83f3c0b45c46d6c8dd5cd6d4ac6e8de29`.
The policy, routing and configuration-generation source paths inspected here
were unchanged in the merged server `7c6e6cdf8df38eb8603855fdc6385a801ab754b4`.
The staged and merged server builds differ elsewhere, so HTTP timings apply to
the staged build. One anonymous client on an empty-policy catalog cannot
establish scaling, performance with populated policies, RTT savings on a remote
database, or an appropriate production pool size.

| Recorded input | SHA-256 |
| --- | --- |
| Seed SQL | `152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276` |
| Honua.Server.dll | `b1739b3fd2d87aaac5e160bcce9a43a9590fca3f3cae7c04584675a3f29adb8f` |
| Honua.Postgres.dll | `312f16127ce6658c272b68f922b64b379a63d54db47459c6f3b7f7e4e2596835` |
