# Paired HTTP servers

The mixed replay uses two Release, framework-dependent Linux x64 builds of Honua
and one private, read-only workload dataset. Both servers run in Production,
with identical 1 CPU / 1 GiB limits, a fixed six-query admission limit, a
six-connection pool with minimum three, and response caching disabled. The
database also has 1 CPU / 1 GiB. A private LocalStack KMS container holds the
two disposable wrapping keys used by the production saved-connection and
data-protection code. The servers use the same keys, PostGIS database,
published metadata, public base URL, and deterministic rows. The load driver
exercises only one server at a time.

## Build the pinned images

Use a clean Honua Server checkout for each revision, the .NET SDK from
its global.json, and access to the dependencies used by that checkout.

| Arm | Honua Server revision | Honua.Server.dll SHA-256 | Honua.Postgres.dll SHA-256 |
| --- | --- | --- | --- |
| Baseline | `9d6b788bdbe1dc7ed14e41c03a1b43bf4eab21f4` | `8e642396e54080afeb7ee9e6b6cc46bb2b56eaedc5698e54d6e8db7a8dadd65b` | `762dbe29ae1dc7084d04f960a018b8b83809f0aca9fd7c14b6e1221590aa5103` |
| Candidate | `99531f8e44a309934fee865534e728f8b60ea769` | `2860a978d577052e1a7e46c76ee2eb706ab7db8f2af3c30a6a79cc322fe097d7` | `6e222ba09aced0068e2c8a3d6aa90456fe350d0574e411ded6a9c5068589c1b5` |

Run the following in each server checkout. The hashes identify the assemblies
used for this campaign.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -m:4 -o artifacts/perf-managed
```

From GeoBench, set BASE_CHECKOUT and CANDIDATE_CHECKOUT to those absolute paths.
The packaging step copies the .NET 11.0.0 runtime, Honua assemblies, native
dependencies and readiness executable into each local image. Run heavy builds
and paired measurements through the shared build lock on the Honua dev host.

```bash
mixed=scripts/honua-performance/follow-up/mixed-http
runtime=$(docker volume create)
sdk=mcr.microsoft.com/dotnet/sdk@sha256:65f3c7c6a25a239ab3e6719f2896147e7b68242ff2d8818dd70498bde6ef8bea
docker run --rm -v "$runtime:/runtime" --entrypoint sh "$sdk" \
  -c 'cd /usr/share/dotnet && cp -a dotnet host shared /runtime/'
"$mixed/image.sh" "$BASE_CHECKOUT/artifacts/perf-managed" "$runtime" \
  "$(git -C "$BASE_CHECKOUT" rev-parse HEAD)" geobench/honua-mixed:9d6b788bdbe1
"$mixed/image.sh" "$CANDIDATE_CHECKOUT/artifacts/perf-managed" "$runtime" \
  "$(git -C "$CANDIDATE_CHECKOUT" rev-parse HEAD)" geobench/honua-mixed:99531f8e44a
docker volume rm "$runtime"
```

## Run the fixture

Choose two free loopback ports and new state and results directories under an
existing parent. Docker Compose v2 must support the !override and !reset YAML
tags. The fixture uses Bash, Python 3, curl, jq, and sha256sum.

```bash
state=/tmp/honua-mixed-state
"$mixed/stack.sh" up "$state" 58987 58988 \
  geobench/honua-mixed:9d6b788bdbe1 geobench/honua-mixed:99531f8e44a
python3 "$mixed/trace-paths.py" "$state" "$state/eligibility-sql.json"
BASELINE_URL=http://localhost:58987 CANDIDATE_URL=http://localhost:58988 \
  FIXTURE="$state/fixture.json" OUT=/tmp/honua-mixed-results "$mixed/paired.sh"
"$mixed/stack.sh" down "$state"
```

The fixture publishes the 100,000 GeoBench points and 400 EPSG:4326 polygons
with source-backed bindings to PostgreSQL. The polygons form a 20 by 20 grid.
Each has a 513-vertex ring and a unique UTC date. Two extra OGC collections
contain copies of eight points with the canonical `objectid` primary key and
eight managed polygons. The polygon collection inherits its resource binding
through a seeded catalog revision. A single 256 by 256 native EPSG:4326 raster
has two bands and four distinct sample values in band one.

The state records the discovered WFS typename and service-local layer indices,
managed object IDs, image IDs, runtime labels and resource limits, layer bindings,
row counts, geometry and raster dimensions, and the input SQL checksums.
Before timing, the optional trace command runs a serial pass through the
private stack and restores its SQL logging configuration. Run it with exclusive
access to both arms. The response and SQL receipts document the eligibility of
each timed case. [HTTP path eligibility](ELIGIBILITY.md)

If setup is interrupted after stack.json is created, run the same down command
to remove that private project's containers and PostgreSQL volume. The state
and results directories remain available for inspection.
