# Saved-source OGC API Features correctness against GeoServer 3.0.1 and 3.0.2

On December 7, 2026, the GeoBench feature campaign exercised Honua and both GeoServer releases through their normal OGC API Features HTTP routes. Each arm provisioned a fresh server and a dedicated PostGIS database with the same 100,000 deterministic points. Honua published the collection through an active saved connection encrypted by its AWS KMS provider using disposable LocalStack keys. The campaign checked the relational binding in the live catalog and verified that both products actually executed page and exact-count queries on `public.bench_points`.

## Verified responses

Each cell counts responses completed inside the three-second measurement window and fully checked against SQL. The two-second warmups and late completions are recorded separately. The mixed workload used ten clients and a deterministic sequence of four medium viewport requests, three equality requests, two range requests and one prefix request per cycle.

| GeoServer release | Server | Small viewport | Medium viewport | Equality | Mixed | Total |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 3.0.1 | Honua | 942 | 224 | 628 | 409 | 2,203 |
| 3.0.1 | GeoServer | 535 | 135 | 483 | 253 | 1,406 |
| 3.0.2 | Honua | 481 | 174 | 404 | 320 | 1,379 |
| 3.0.2 | GeoServer | 633 | 147 | 582 | 285 | 1,647 |

All four arms passed the same 12 HTTP preflight probes, including descending order. All 6,635 in-window responses passed the HTTP status, encoding, exact count, ordered feature ID, projected property and geometry checks. The complete event archive contains 11,004 full validations across measurement, warmup and drain, with zero invalid responses or cancellations. The campaign compared each arm against its own SQL oracle, and the four oracles yielded identical expected features and counts. Each GeoServer installation passed the live sorting check and reported matching core and OGC API Features JAR versions.

This experiment establishes HTTP correctness on these routes and fixture. The server and database each had four CPUs and 4 GiB of memory, the source connection budget was six, and the local k6 generator had eight CPUs and 4 GiB. The baseline used exact counts, identity encoding and no exact response cache. The short windows, local generator, diagnostic KMS and Release JIT Honua build limit performance interpretation. The five-pair comparison requires calibrated private routing to a separate generator and a production-provider run with the qualifying Honua image.

## Reproduce and inspect

Load the image IDs in `reproduce.sh` into the Docker engine, including both GeoServer images with their matching extensions. The script verifies the deterministic dataset hash, launches the source repository's pinned disposable KMS helper on a private Docker network, and calls the normal campaign entry point in opposite server order for the two versions. Set `HONUA_CHECKOUT` to a local checkout containing Honua revision `3a8f725a7c767f39dca13f882325ae469244764f`. Run the following in a reserved benchmark slot from the GeoBench root. [GeoServer build inputs](../../honua-optimization-campaign.md)

```bash
bash docs/evidence/dual-feature-smoke-20261207/reproduce.sh results/dual-feature-repeat
```

The receipt records image identities, JAR hashes, SQL trace counts, reference counts, checksums of raw measurements and validation totals. The gzip TSV retains one event per full semantic validation for every timed request, including warmup and drain. To check the digest and recount the published cells using Python's standard library, run the following in this evidence directory. [Receipt](receipt.json) · [Completion events](events.tsv.gz)

```bash
python3 - <<'PY'
from collections import Counter
import csv, gzip, hashlib, json
from pathlib import Path

receipt = json.loads(Path("receipt.json").read_text())
events = Path("events.tsv.gz")
assert hashlib.sha256(events.read_bytes()).hexdigest() == receipt["events_sha256"]
with gzip.open(events, "rt") as stream:
    counts = Counter((r["geoserver_version"], r["server"], r["scenario"], r["window"], r["phase"])
                     for r in csv.DictReader(stream, delimiter="\t"))
for version, campaign in receipt["campaigns"].items():
    for server, arm in campaign["arms"].items():
        for scenario, windows in arm["measurement"].items():
            for phase, row in windows.items():
                assert counts[version, server, scenario, phase, phase] == row["verified"]
                assert counts[version, server, scenario, phase, "drain"] == row["drain"]
            print(version, server, scenario, windows["measurement"]["verified"])
PY
```

The verifier also rechecks original artifact hashes, executable snapshot hashes, executed source traces, fully validated in-window and drain counts, and the cross-product oracle equality when the private raw campaign directories are available. Fresh runs have different request totals and raw file hashes. The expected feature sequences and counts remain reproducible from the pinned fixture. [Verification script](verify.py)
