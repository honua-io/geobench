# Concurrent source credential decryption in OGC API Features

At ten virtual users, the 35-feature page improved in all three pairs. Median throughput across the three parent runs was 260 requests/s and the candidate reached 665 requests/s. Median HTTP p95 fell from 55.0 to 21.8 ms. Within matched pairs, throughput rose 126%–182%, p95 fell 53%–68% and observed KMS decrypts per page fell from 1.00 to 0.282. [Paired estimates and ranges](table.md)

For the 100-feature page at ten users, all three pairs reduced KMS demand, with a median of 1.00 decrypts per page for the parent and 0.46 for the candidate. Paired throughput ranged from −36.6% to +30.7% (median +11.8%) and p95 from −25.8% to +52.2% (median −9.6%). At one user both builds needed approximately one decrypt per page. Median paired throughput declined 25.2% for 35 features and 21.6% for 100. Both serial rows changed direction between pairs. [All 24 HTTP and KMS windows](windows.json)

Keep the candidate on its experiment branch. Repeat both serial controls and the medium row with a separately calibrated load generator before considering it for the server default. All 76,982 in-window responses passed the configured per-request checks. Another 136 completed during drain. The measured k6 processes performed 779 full-payload checks, and each block passed an independent full-page preflight. Invalid and cancelled request counts were zero. [SQL and validation receipts](blocks/)

Honua's per-request trace identified managed credential decryption as the largest measured stage on a 35-feature viewport. This experiment compares the previous Release with a change that batches requests for the next authorization decision on the same unchanged source. Waiters never join an unwrap that was already dispatched when they arrived. The implementation scopes batching to the tenant, source, update timestamp, key version, connection binding and ciphertext. [Earlier stage measurements](../ogc-bbox-stages-20261206/README.md) · [Parent](https://github.com/honua-io/honua-server/commit/99531f8e44a309934fee865534e728f8b60ea769) · [Candidate and tests](https://github.com/honua-io/honua-server/commit/3a8f725a7c767f39dca13f882325ae469244764f)

## Workload

Both arms ran the complete managed Release build for Linux x64, using the same eight pinned base layers and the same installed .NET runtime. All 335 runtime files and their permissions matched. Of 224 published application files, 169 matched byte for byte and the other 55 were Honua assemblies and symbols. Both installations had identical dependency and runtime manifests, Npgsql and entrypoints. Each arm had a dedicated PostGIS database with the same 100,000-row fixture, exact counts, fixed six-connection query admission and response caching disabled. Every block checked ordered IDs, attributes, geometry and counts against a SQL-derived oracle. [Image receipts](images.json) · [Fixture and oracle checks](fixtures.json)

The 35-match viewport returned all 35 features. The 7,603-match viewport returned the first 100 ordered features. Each cell ran three pairs with parent first, candidate first, then parent first. Each block used a fresh 15-second warmup and a 20-second measurement at one or ten closed-loop virtual users. Native k6 HTTP p95 uses valid in-window completions. Throughput is in-window completions per second. The KMS window spans the process setup GET, timed GETs and drain. The exporter reconciles its page count against the source SQL statements and verifies the hashes of KMS logs, k6 samples and PostgreSQL snapshots. [Reproduction commands](../../../scripts/honua-performance/follow-up/bbox/README.md#concurrent-source-credential-diagnostic)

The application, PostgreSQL, k6 and the AWS KMS emulator shared one host. The KMS count includes successful periodic background decrypts. With both servers idle, the dedicated emulator logged two such calls in one minute. With the parent alone it logged three in three minutes. Each measured window reports the actual observed total without subtracting a fitted correction. [Idle with both arms](kms-idle-both.json) · [Idle with the parent](kms-idle.json)

## What varied across the medium and serial blocks

Time until the first byte accounted for 99.4%–99.7% of mean HTTP duration on the medium page. Each medium GET generated one ordered page query and one exact count. Each query hit 2,828 shared buffer blocks per GET, with zero shared reads and zero temporary reads or writes across all twelve medium blocks. The same logical work took substantially different amounts of time in PostgreSQL. [Per-block HTTP phases and SQL](timing.csv)

| Clients | Pair | HTTP mean, parent → candidate (ms) | Source page + count mean, parent → candidate (ms/GET) |
| ---: | ---: | ---: | ---: |
| 1 | 1 | 61.4 → 78.3 | 43.4 → 56.3 |
| 1 | 2 | 46.3 → 61.3 | 33.5 → 43.8 |
| 1 | 3 | 39.6 → 34.8 | 28.5 → 25.7 |
| 10 | 1 | 99.8 → 156.9 | 42.5 → 72.6 |
| 10 | 2 | 110.4 → 84.6 | 47.4 → 42.2 |
| 10 | 3 | 134.1 → 120.1 | 56.4 → 59.2 |

The table uses arithmetic means. The HTTP sample includes the measured process's workload completions and drain, and excludes setup. The PostgreSQL window also includes one setup GET. The sums of per-call planning and execution times leave out application and queue time. PostgreSQL page and count time represented about 71%–74% of serial mean HTTP and 42%–50% at ten clients. The third ten-client pair improved HTTP with slightly slower source SQL. [Receipt extractor](timing.py)

For the serial 35-feature page, the HTTP means were 12.8 → 20.0, 9.9 → 13.2, and 13.7 → 11.4 ms. The corresponding page SQL means were 0.77 → 1.22, 0.63 → 0.81, and 0.87 → 0.70 ms. Both builds made approximately one KMS call per serial request. Most of the serial difference came before the first byte and outside the page statement. These measurements lack separate provider, scheduler, allocation and lock-wait durations.

An arriving request takes one dictionary lock. The worker takes it again once per completed batch to dispatch the next fresh authorization or remove the entry. Hashing, ciphertext copying, the provider call, and task completion take place outside the lock. A single-client request still pays for copying, hashing and a completion source. A direct timing of those steps with a fixed-latency key provider would isolate candidate overhead. The medium page and count already reuse one source connection lease. The earlier ten-client parent trace measured p95 source pool checkout at 0.04 ms for small and 0.05 ms for medium. The separate fixed-admission wait reached 34.91 ms p95 on medium. Shortening the time queries hold an admitted connection targets that queue. [Batch implementation](https://github.com/honua-io/honua-server/blob/3a8f725a7c767f39dca13f882325ae469244764f/src/Honua.Server/Features/Operations/ManagedConnectionEncryptionService.cs#L26) · [Page and count lifetime](https://github.com/honua-io/honua-server/blob/3a8f725a7c767f39dca13f882325ae469244764f/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.cs#L219) · [Earlier stage trace](../ogc-bbox-stages-20261206/README.md)

## Equality and mixed follow-up

In the earlier 100,000-row campaign, one equality preflight returned the first 100 of 9,977 park features. PostgreSQL took 3.931 ms for an ordered primary-key page with a category filter and 1.766 ms for the index-only exact count. Standalone equality p95 ranged from 61 to 139 ms across Honua's three ten-client rounds. A diagnostic for that row should alternate the credential parent and candidate with isolated equality traffic and record provider duration, batch wait, admission, page and count. The existing equality evidence gives no ten-client breakdown of those stages. [Equality preflight plan](equality-plan.txt) · [Historical standalone and mixed HTTP](../ogc-mixed-20261205/README.md)

The equality row also has five or six interior container CPU samples per measured round. Across all three Honua rounds, the median database CPU ranged from 93% to 114% of one core and the API from 121% to 169%. GeoServer's corresponding ranges were 83%–120% and 379%–398%. These samples describe container CPU usage during the interval. They provide no per-stage wait duration or cause for the HTTP gap. [Historical equality CPU samples](equality-cpu.csv)

In the same mixed replay, the medium bbox was 40% of traffic and accounted for 565 of Honua's 572 requests at or above each repetition's mixed p95. Measure source page and exact count on that shape first, then repeat the original mix with per-shape p95 and counts. The credential experiment above measured bounding boxes only.

Both projections can be regenerated from their original campaign directories.

```bash
python3 docs/evidence/credential-batching-20261206/timing.py results/credential-ab-20261206
python3 docs/evidence/credential-batching-20261206/equality-cpu.py results/dec05-gs301-v1
```
