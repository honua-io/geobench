# Fixed-concurrency OGC viewport comparison

The experiment sends a single sorted OGC API Features request shape per block. The narrow Tokyo box returns all 35 matches. The medium box returns the first 100 of 7,603 matches. Each of the three local Docker Compose projects has a dedicated database, load generator and application. Each container has a four-CPU, 4-GiB limit. Honua reads the registered public PostGIS source, reports exact counts and serves each request with response caching disabled. GeoServer sorts by the exposed primary key. Both use a six-connection maximum and a three-connection minimum.

## Rebuild the images

Use the same Release framework-dependent JIT publish and packaging commands for Honua git revisions `99531f8e44a309934fee865534e728f8b60ea769` and `9088a6cbedcf6f94dd2b17dbf0a7a41c18201ff3`. Set the checkout paths to those revisions, and choose distinct output tags when running `image.sh`. Save each resulting immutable Docker ID in `HONUA_IMAGE` and `CANDIDATE_IMAGE`. [Publish and image build](../mixed-http/SETUP.md#build-the-pinned-images)

For GeoServer, download the matching official `geoserver-3.0.1-ogcapi-features-plugin.zip` to an empty `BUILD_DIR` and verify its hash before building. The upstream GeoServer 3.0.1 image, extension and GeoTools version are part of the measured system. [3.0.1 extension](https://sourceforge.net/projects/geoserver/files/GeoServer/3.0.1/extensions/geoserver-3.0.1-ogcapi-features-plugin.zip/download)

```bash
bundle=geoserver-3.0.1-ogcapi-features-plugin.zip
base=docker.osgeo.org/geoserver@sha256:0d8f286974707a6cce2d2b6d894b72a118dc10ee74b807e4cd0717c84200057a
printf '%s  %s\n' 2c4f0ca5ce909ea27ba406f020278bc8dd3845fa2fd1044aa2f7c67db48b1aa8 "$BUILD_DIR/$bundle" | sha256sum -c -
sed "/^USER root/a COPY $bundle /opt/additional_libs/" adapters/geoserver/Dockerfile.features > "$BUILD_DIR/Dockerfile"
docker build --build-arg BASE_IMAGE="$base" -t geobench-geoserver:features-3.0.1 "$BUILD_DIR"
GEOSERVER_IMAGE=$(docker image inspect -f '{{.Id}}' geobench-geoserver:features-3.0.1)
docker pull postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f
docker pull grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755
```

## Run the comparison

Use Python 3.11+, Bash and Docker Compose v2. Run the following commands from this repository's root with a fresh private state directory and unique Docker prefix. Set `HONUA_CHECKOUT` to the base Honua source checkout with the KMS startup script. The KMS container provides two disposable keys for the normal Honua saved-connection and data-protection paths. Docker assigns loopback ports automatically. Each private `handoff.json` contains the assigned port, container identifiers and disposable credentials.

```bash
set -euo pipefail
prefix=gb-bbox-replay
state=$PWD/results/bbox-replay
bbox=scripts/honua-performance/follow-up/bbox
mkdir -m 700 -p "$state"
python3 data/small/generate.py
docker network create "$prefix-kms"
(umask 077; bash "$HONUA_CHECKOUT/scripts/ci/start-test-kms.sh" "$prefix-kms" "$prefix-kms" > "$state/kms.env")
setup_arm() { python3 "$bbox/experiment.py" --state "$state" setup "$1" --project-prefix "$prefix" --image "$2"; }
run_blocks() { python3 "$bbox/experiment.py" --state "$state" measure "$@"; }
setup_arm honua "$HONUA_IMAGE"
setup_arm geoserver "$GEOSERVER_IMAGE"
run_blocks --prefix pair --shape bbox-small --pairs 3
run_blocks --prefix medium --shape bbox-medium --pairs 1
setup_arm candidate "$CANDIDATE_IMAGE"
run_blocks --second candidate --prefix change --shape bbox-small --pairs 3
run_blocks --second candidate --prefix mediumchange --shape bbox-medium --pairs 3
python3 "$bbox/export.py" --state "$state" --output "$state/shareable"
```

The driver uses the committed v1 corpus and a fresh SQL oracle from each database. Every round alternates which arm runs first. Each block warms ten closed-loop clients for 30 seconds and then starts a separate 30-second k6 process. Each process makes one setup GET that verifies every feature, field, geometry and the exact count. All subsequent requests receive lightweight checks and approximately one in 100 receives full validation. The exporter checks both complete input objects, preflight flags and observed request IDs, completion/drain counts and failures. It verifies raw and snapshot hashes against the stored per-block receipts, recomputes each distribution, and counts the native HTTP duration samples used for its percentiles. Keep background traffic and heavy builds off the host during measurement. On the shared Honua host also run this sequence under the shared build reservation. The driver itself takes the GeoBench measurement lock.

### Concurrent source credential diagnostic

The credential experiment compares the same Honua parent with server commit `3a8f725a7c767f39dca13f882325ae469244764f`. The candidate batches concurrent unwrap requests for an authorized, unchanged source. A serial client tests for overhead, and ten clients test whether batching reduces KMS traffic and improves delivery under contention. The two viewport sizes vary the cost of reading and serializing the page. The KMS emulator, k6, application and database run on one host. These measurements characterize this fixture and the local emulator's latency.

Build both revisions with the linked mixed HTTP recipe. Start a dedicated KMS and the two Honua fixture arms using the commands above. Pass the immutable image IDs to `setup_arm honua` and `setup_arm candidate`. Use a fresh state directory and run the matrix under the shared host reservation.

```bash
python3 "$bbox/credentials.py" --state "$state" --output "$state/fixture-parity" --verify-fixtures
for clients in 1 10; do
  for shape in bbox-small bbox-medium; do
    run_blocks --second candidate --prefix "$shape-${clients}vu-" --shape "$shape" \
      --pairs 3 --seconds 20 --warm-seconds 15 --vus "$clients" --kms-container "$prefix-kms"
  done
done
python3 "$bbox/credentials.py" --state "$state" --output "$state/shareable"
python3 "$bbox/credentials.py" --output "$state/shareable"
```

Each cell has three pairs in baseline/candidate, candidate/baseline, baseline/candidate order. Retain native p95, requests per second and KMS decrypts per delivered page for every pair. The KMS observation window includes the setup GET and drained requests. The exporter reconciles its denominator against PostgreSQL page calls and verifies the hash of the matching KMS logs. Compare paired changes and retain their range when judging consistency. A decrease in KMS calls alone measures provider demand. Adoption also depends on delivery latency and throughput under both serial and concurrent load.

PostgreSQL statement counters bracket each measured k6 process, including its setup GET and drain. Both databases have planning statistics enabled, `pg_stat_statements.track=top`, statement logging disabled and `auto_explain` preloaded with logging disabled. SQL sums include background work on the same database. Timed HTTP percentiles use native k6 request duration for in-window completions. Throughput divides those completions by the configured measurement duration, 20 seconds for the credential experiment and 30 seconds for the original viewport experiment. The shared host and in-container generator were uncalibrated. Preserve repeated-block variability when interpreting results. [SQL window classifier](../metadata/bbox_window.py)

Each raw state directory contains k6 JSONL, load logs, full oracles, before/after statement counters and replay configuration. The compact export includes both per-block JSON files, resource limits and effective settings, independent oracle feature hashes and the block order. To regenerate the aggregate table from the compact evidence alone, run:

```bash
python3 "$bbox/report.py" docs/evidence/ogc-bbox-20261206
```

To remove only these private fixture stacks after inspection, run the following commands with the same prefix and state.

```bash
for arm in candidate geoserver honua; do
  docker compose -p "$prefix-$arm" -f "$state/$arm/compose.json" down -v
done
docker rm -f "$prefix-kms"
docker network rm "$prefix-kms"
```
