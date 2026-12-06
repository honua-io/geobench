# Profile OGC bounding-box requests on the mapped PostGIS reader

This diagnostic replays GeoBench’s 35-result and 7,603-result bounding boxes against the same 100,000-point dataset and records elapsed application stages for each HTTP response. Both queries ask for the first 100 rows sorted by `id`, exact `numberMatched`, and identity-encoded GeoJSON. The archived oracle contains the full expected first pages. The protocol assumes a dedicated service and database with no concurrent writers.

## Build the diagnostic image

Use the integrated Honua source and its ordinary managed release build. Run the following from a fresh Honua worktree at `99531f8e44a309934fee865534e728f8b60ea769`, with `STAGES` set to this GeoBench script directory. The overlay checks the benchmark image identity and replaces the three assemblies containing elapsed-time probes. The resulting image exposes a diagnostic endpoint and is intended for the isolated benchmark network.

```bash
git apply "$STAGES/diagnostics.patch"
dotnet publish src/Honua.Server/Honua.Server.csproj \
  -p:Configuration=Release -p:RuntimeIdentifier=linux-x64 -p:SelfContained=false \
  -p:PublishAot=false -p:PublishTrimmed=false -p:HonuaStoreProfile=postgis \
  -p:HonuaProtocolProfile=all -p:HonuaUbuntuRuntimePublish=true \
  -p:HonuaUseSkiaNoDependencies=true -p:NuGetAudit=false \
  -p:RestoreLockedMode=false -p:RunAnalyzers=false -p:PublishDir="$PWD/artifacts/perf-managed"
"$STAGES/overlay.sh" "$PWD/artifacts/perf-managed"
```

Launch a sibling of the provisioned baseline with this image, loopback-only host port and the baseline’s environment, limits and database. Leave other application replicas idle. Match the recorded fixture’s number-matched policy, feature-link setting, encrypted source binding, response-cache setting and bounded database admission. Record the baseline and diagnostic image identities. An exact HTTP response cache or a source binding on a different dispatch path can skip expected probe sites and cause analysis to fail.

## Replay and summarize

Run from the GeoBench worktree on the same host as the services. Set `DIAG` and `BASE` to the respective loopback HTTP origins. Reserve one uninterrupted shared timing slot. Results files are written once, so choose a fresh directory for each replay. Both arms perform identical HTTP requests, with the diagnostic arm adding a request correlation header. The original server image serves the unmarked arm.

```bash
command_dir=scripts/honua-performance/follow-up/ogc-bbox-stages
oracle=docs/evidence/ogc-bbox-stages-20261206/oracle.json.gz
node "$command_dir/replay.mjs" "$DIAG" "$oracle" "$out/raw" paired 3 20 "$BASE"
python3 "$command_dir/analyze.py" "$out/raw" "$out/stages.json"
```

The Node HTTP agent keeps up to ten HTTP/1.1 sockets alive. Ten clients issue sequential requests with zero think time. Each image warms both shapes with five requests per client and then completes three 200-request windows per shape. Each round alternates both the image order and the order of the two shapes. Window timing ends when all bodies arrive. After each window the client validates every HTTP status, content type, content encoding, exact matched and returned counts, returned ID order, point coordinates and projected attributes against GeoBench’s feature oracle. It also requires every measured trace to match a client-generated request ID, rejects duplicate stages and writes statuses and byte counts with the raw timing rows. Server traces are drained after requests finish. Each window’s total wall duration includes client scheduling and HTTP body handling. JSON parsing, oracle validation, compression of records and draining traces happen between windows.

## Interpret the stages

The patch adds timestamp calls to the ASP.NET Core pipeline, OGC handler, mapped source reader and bound PostGIS connection provider. Server measurements use a monotonic clock with frequency recorded in the trace. `exclusive_ms` divides the server middleware interval into successive boundaries. `inclusive_ms` reports selected nested spans separately. Per-request exclusive durations sum to the application interval. Cross-client durations overlap because requests run concurrently.

| Stage | Work covered |
| --- | --- |
| `pre_handler`, `collection_access`, `reader_resolution` | ASP.NET pipeline before entering the handler, lookup/access validation for the collection, and resolution of the source-backed reader, respectively. |
| `source` | Full awaited `featureReader.QueryAsync` call, including read-security handling, binding, connection, page and optional count. |
| `binding_resolution`, `binding_decryption` | Bound connection-string lookup and the nested awaited decrypt call. Decryption includes the provider’s local work and awaiting its managed-key service. |
| `admission`, `pool_open` | Fixed query gate wait and Npgsql connection checkout/retry, timed separately on the bound feature connection. Metadata may use other connections earlier in the pipeline. |
| `page_execute_to_reader`, `page_read_materialize` | Build/execute the feature SELECT until the data reader becomes available, then read its rows and construct managed features. Transfer and work in PostgreSQL can overlap these intervals. |
| `count` | Exact count query and associated command setup for a full first page. The 35-row first page supplies its own exact count. |
| `geojson_encode`, `execute_response` | Encode point features into the raw GeoJSON payload, then later execute the ASP.NET result/write and unwind middleware. |
| `http_ms` | Time from Node request dispatch through receiving the final response body bytes. Client and server timestamp origins are independent. The separately computed `http_minus_app_ms` subtracts elapsed durations for matching requests, and can be negative when middleware unwinding continues after the client receives the body. |

For each window the analyzer reports mean, median and nearest-rank p95. `tail_mean` is the mean time in a stage among the slowest 5% of that window’s complete HTTP responses. These exclusive means can be added within the same tail cohort. `mean_concurrent` divides accumulated elapsed time by the span from the earliest marked ingress to the latest marked egress. It estimates how many requests occupied a stage averaged across the window, including asynchronous waits. CPU usage and database execution duration require separate counters. Absolute stage p95 values use each stage’s own ordering.
