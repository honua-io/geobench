# Honua mixed HTTP replay

This replay exercises nine integrated changes through public endpoints. A cycle includes each of the following 14 requests once. The resulting 10/14 eligible share (71.4%) is an input to the experiment. Traffic logs from a deployment would be needed to estimate its eligible share.

| Requests per cycle | Endpoint and eligibility |
| ---: | --- |
| 2 | OGC API Features serves one numeric-ID point in native CRS as JSON. The second request presents the item ETag and expects HTTP 304. |
| 1 | OGC API Features returns eight named polygons with 513 vertices per ring. Selecting a property exercises the encoded geometry reader. |
| 1 | FeatureServer projects two attributes from 16 polygons with geometry omitted. |
| 1 | FeatureServer returns a PBF page of 128 native XY points. |
| 1 | ImageServer samples four points in order on one two-band raster block. |
| 1 | ImageServer identifies both bands at the first sample point. |
| 1 | FeatureServer returns the polygon layer's count and extent together. |
| 1 | WMS GetMap substitutes the nearest available time for an instant between two polygon dates. |
| 1 | WFS GetFeature returns eight GML members with one named property. |
| 4 | Controls request the OGC point as GML, FeatureServer polygons with geometry, a WMS map at the layer's default time, and WFS GML with geometry. |

Point both servers at the same published fixture with equivalent resource limits, fixed DB admission, and exact-response caching disabled. Use a collection with numeric primary key `objectid` for the native JSON/304 pair, a managed polygon collection with an encoded GeoJSON reader for the complex page, and a mapped `id` point collection for the GML control. Set the published collection IDs, managed polygon starting ID, service-local layer IDs and WFS typename in a copy of [fixture.json](fixture.json). Keep that file with the results. Both arms must use the same service and layer identifiers. The driver uses a fixed HTTP Host header so absolute self-links compare across ports.

```bash
BASELINE_URL=http://localhost:18081 CANDIDATE_URL=http://localhost:18082 \
FIXTURE=/path/to/published-fixture.json OUT=/tmp/honua-mixed-run \
  bash scripts/honua-performance/follow-up/mixed-http/paired.sh
```

On the shared Honua development host, run the timed replay under the global build reservation.

The runner probes all endpoints and an exact-time reference map before sending load. The map for the intervening time must match the reference and differ from the default-time map. The oracles check raster locations and band values, PBF XY stride and row count, polygon coordinates and rings, projected fields, feature IDs, ETags and GML geometry inclusion. Canonical XML and JSON comparisons omit response generation timestamps. PBF and PNG representations must match byte for byte between revisions. Each timed request checks its own revision's response fingerprint and HTTP status after reading the body.

Three paired waves run baseline/candidate, candidate/baseline, baseline/candidate. The default is four continuously requesting clients, two untimed warmup cycles per client per block, and 60 measured cycles per block. Override `PAIRS`, `CLIENTS`, `CYCLES`, and `WARMUP` as needed. Each wave uses a different seeded permutation. Both arms in a pair receive the same request order and client assignments. A client's next request starts after its previous response has been checked. Latency spans request start through the final response byte. Aggregate throughput also includes client scheduling and validation between requests.

The result directory contains one JSON file per probe, one per measured block with request-level timings, and a summary. The summary reports nearest-rank p95 over the requests in each block, p95 over successful requests, attempted and successful requests per second over block wall time, errors, offered and successful eligible requests, and median/minimum/maximum across pairs. A failed preflight stops the replay. A response failure during warmup or timing is saved. The runner finishes the remaining pairs and exits nonzero after writing the complete summary. Warmup failures appear separately from measured errors. Per-endpoint throughput is that endpoint's contribution to the mixed workload. Per-endpoint latency includes competition from the other endpoints. For separate probes, single blocks, and resummarizing existing runs, see `python3 replay.py --help`.
