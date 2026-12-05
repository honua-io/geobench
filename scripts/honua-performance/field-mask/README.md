# Scoped field-mask validation on OGC feature pages

Run this probe with two managed PostgreSQL/all-protocol Honua publishes, Docker
Compose v2, Python 3 and a free loopback HTTP port. The PostgreSQL network
namespace must allow a temporary NET_ADMIN helper to attach a netem qdisc.
The script creates a private Compose project, database, seed and runtime volume.
It removes its containers and volumes on exit. Reserve a quiet host for the run.

Build the baseline and candidate from their separate Honua Server checkouts
using the SDK in each checkout's global.json. Use the approved remote build
runner where required by the server repository.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -m:4 -o artifacts/perf-managed
```

Run from GeoBench. The final argument must be a new directory whose parent
already exists.

```bash
scripts/honua-performance/field-mask/run.sh \
  /path/to/base/artifacts/perf-managed /path/to/candidate/artifacts/perf-managed \
  49215 /path/to/new-result
python3 scripts/honua-performance/field-mask/probe.py summarize /path/to/new-result
```

The replay uses a deterministic 100,000-point source-backed layer and the
OmitWhenExpensive count policy, with one CPU and 1 GiB each for PostgreSQL
and Honua. Database admission and pool ceilings are six, and the pool minimum
is three. Server processes start in baseline, candidate, candidate, baseline
order. Each runs both the local Docker network and an additional 8 ms of
delay on PostgreSQL egress. A client on the same Docker network records five
ICMP probes per network condition. The second pair runs the network and policy
conditions in reverse order.

Two fixtures exercise the anonymous validator. A policy for another role masks
population through the fail-closed fallback. Adding a wildcard role policy on
temperature selects that mask while leaving population visible. Every policy
change takes effect in the current process. Each window checks an explicit
rejection for the hidden property, checks a projection onto the visible property, and warms the 100-feature category-equality
page ten times. The sample then uses one new HTTP connection for 41 successful
pages. All 41 count toward the SQL totals, and the last 40 contribute to elapsed
HTTP percentiles. Timing ends when the full body arrives, before decompression
and JSON validation. Quantiles pool the two process windows for each build and
condition. Each response must have the expected feature IDs, order, names,
categories, coordinates, visible field and hidden field. A SHA-256 fingerprint
covers the full decoded page apart from its timestamp and the host in its links.

The private output includes normalized PostgreSQL statements, HTTP observations,
RTT samples, binary and seed hashes, and a summary. The summarizer checks the
expected role, scoped and all-layer mask execution counts before emitting
results. The independent feature-reader policy SELECT remains in the all-layer
count in both builds.
