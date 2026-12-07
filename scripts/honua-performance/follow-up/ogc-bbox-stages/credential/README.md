# Equality credential timing

This diagnostic compares the same ordered 100-feature point page against two Honua builds using one and ten closed-loop Node clients. Each arm uses its own copy of the checksummed GeoBench source database. Both use the same managed KMS emulator and share the host with the load generator. Use these traces to locate time within a request. A calibrated, separately hosted load generator is required for a comparative scorecard.

## Build and record

Create two clean Honua Server worktrees at the following revisions.

| Worktree | Revision |
| --- | --- |
| Parent | `99531f8e44a309934fee865534e728f8b60ea769` |
| Candidate | `3a8f725a7c767f39dca13f882325ae469244764f` |

Set `ROOT` to the absolute GeoBench checkout, `PARENT` and `CANDIDATE` to the corresponding server checkouts, and `RUNTIME` to the existing Docker volume containing the matching Linux .NET runtime. The harness packages the release binaries and the same runtime into two pinned-base OCI images. Each compile runs under the build host's normal reservation. Copy each complete publish back to `artifacts/perf-managed` in the corresponding worktree if using a remote build host.

```bash
PROBES="$ROOT/scripts/honua-performance/follow-up/ogc-bbox-stages/credential"
for tree in "$PARENT" "$CANDIDATE"; do
  (
    cd "$tree"
    bash "$PROBES/apply.sh"
    dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
      --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
      -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all -p:HonuaUbuntuRuntimePublish=true \
      -p:HonuaUseSkiaNoDependencies=true -p:NuGetAudit=false -p:RestoreLockedMode=false \
      -m:4 -o artifacts/perf-managed
  )
done
```

Reserve an idle measurement host. Choose an unused, local-only `PREFIX` for Docker resource names and `STATE` for a new directory, for example `$ROOT/results/equality-stages`. Run the following in the GeoBench checkout.

```bash
bash "$PROBES/campaign.sh" "$PARENT" "$CANDIDATE" "$RUNTIME" "$STATE" "$PREFIX"
python3 "$PROBES/run.py" --output "$STATE/equality"
python3 "$PROBES/table.py" "$STATE/equality/summary.json" "$STATE/equality-stages.csv"
```

The first command checks installed runtime and publish files, provisions and verifies each SQL source fixture, runs equality, then captures the medium viewport plans. The second command verifies the saved timing windows offline and regenerates their summary. Keep the state private. Its `kms.env` and `handoff.json` files contain test authorization material. Share only the sanitized fixture receipts, `equality/` and `medium-plan.json`.

## Measurement

Each client checks the status, exact matched count, returned count, attributes, geometry and IDs in source order for every response. Bodies are retained until each timed window ends so JSON parsing and validation do not enter its elapsed time. One client issues 75 warm-up requests per arm, then 150 requests per arm per pair. Each of ten clients issues 15 warm-up requests per arm, then 40 requests per arm per pair. The parent runs first in pairs one and three. The candidate runs first in pair two. Throughput uses elapsed wall time for all completions in the fixed-work block. HTTP p95 uses client-observed body-completion times.

Requests carrying the diagnostic header receive a unique trace ID. Each build records the same HTTP, pool, SQL and managed-unwrapping boundaries using its process monotonic clock. The candidate also records fingerprint, dictionary-lock acquisition, enrollment, wait for a fresh authorization, dispatch, completion and continuation resumption. A queued request can join the next authorization before dispatch. Each waiter receives that invocation's measured begin and end timestamps. Distinct timestamp pairs count physical provider dispatches. The KMS emulator's successful decrypt log bounds this count independently and may include idle worker requests. The printed unwrap duration is the provider operation as observed by the server. It includes waiting for the emulator and the runtime scheduler. Probe allocations and extra timestamp recording affect both arms, with additional marks for the candidate.

After all equality windows finish, the parent serves 24 ordinary warm-up requests and one traced medium viewport request. PostgreSQL logs the executed page and count statements and their real plan predicates. A bound geometry literal in a spatial predicate identifies a custom plan, a positional parameter there identifies a generic plan, and ambiguous evidence yields an undetermined result. Query text with placeholders alone cannot distinguish them.

To dispose of the private stacks after examining results, use the exact prefix and state directory supplied above.

```bash
for arm in honua candidate; do
  docker compose -p "$PREFIX-$arm" -f "$STATE/$arm/compose.json" down -v
done
docker rm -f "$PREFIX-kms"
docker network rm "$PREFIX-kms"
```
