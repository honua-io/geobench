# Single-pass viewport page and count over HTTP

Returning the page and exact count from one key scan raised medium-viewport throughput by a median 48.2% at ten clients and lowered p95 by 34.2%. The mixed workload gained 39.1%. The small viewport lost a median 19.6%, so the statement cannot replace the current page for every first page. All 8,400 responses matched the source oracle. [Per-pair results](summary.json) · [Fixtures and run order](manifest.json) · [Source oracle](oracle.json.gz)

| Workload, ten clients | Control req/s · p95 ms | Key window req/s · p95 ms | Median paired throughput | Median paired p95 | Source SQL ms/request, control → key window |
| --- | ---: | ---: | ---: | ---: | ---: |
| Medium viewport, 7,603 matches, 100 returned | 107.1 · 125.9 | 152.7 · 90.9 | +48.2% | −34.2% | 44.23 → 27.84 |
| Mixed, 40% medium viewports | 195.5 · 88.4 | 301.3 · 49.4 | +39.1% | −40.6% | 20.30 → 11.04 |
| Small viewport, 35 matches | 659.7 · 21.1 | 515.1 · 26.1 | −19.6% | +23.7% | 0.70 → 1.11 |
| Empty viewport | 651.4 · 20.3 | 619.9 · 21.8 | +4.3% | +23.9% | 0.04 → 0.04 |

The req/s and p95 columns are medians of five pairs. Each paired change is the median of the five per-pair ratios.

| Workload | Paired throughput change, pairs 1–5 | Pairs with ≥25% more throughput and no higher p95 |
| --- | --- | ---: |
| Medium viewport | +42.6%, +59.9%, +83.6%, +15.9%, +48.2% | 4 of 5 |
| Mixed | +57.6%, +41.8%, +39.1%, +17.9%, +30.3% | 4 of 5 |
| Small viewport | +6.2%, −29.4%, −5.8%, −19.6%, −24.0% | 0 of 5 |
| Empty viewport | −11.8%, +34.0%, +4.9%, −19.6%, +4.3% | 1 of 5 |

The empty viewport ran the same 0.04 ms of source SQL in both arms and still moved between −19.6% and +34.0%. That spread is the noise floor of this shared host at about 650 req/s, and the small-viewport loss should be read against it. The small viewport's extra 0.41 ms of SQL does not account for a 4 ms longer request, so the remaining cost is outside the measured statements.

## What ran

Both arms used the same image, built from Honua Server `97e21e5454f013c4e95bed86359107587ec6f34a`. The candidate container set `GEOBENCH_DIAGNOSTIC_KEY_WINDOW=1`, which routes an eligible first page of 100 rows from `public.bench_points` through one statement. That statement reads the matching keys once, counts them with a window function and joins the first 100 keys back for the projected row. The control reads the page and runs a separate exact count when the page fills. The switch is a diagnostic for one table.

`pg_stat_statements` snapshots bracket every block. Each candidate block on a viewport workload recorded exactly one key-window statement per request and no page or count statement. Each mixed block recorded 80 key-window statements and 120 page and count pairs for its 200 requests.

Each arm had its own PostGIS container loaded from the checksummed 100,000-point dataset, with four CPUs and 4 GiB per service, exact-response caching disabled and fixed database admission. A LocalStack KMS emulator served both arms. Ten closed-loop clients sent 20 requests each per block after a five-request warmup. Five rounds alternated which arm ran first and reversed the workload order on even rounds. The load generator shared the host with both stacks, so these figures are a local diagnostic.

## Reproduction

Publish the server revision above with the campaign's Release settings and package it with `scripts/honua-performance/follow-up/mixed-http/image.sh`. Then run the following from the repository root under the shared build lock, with `HONUA_IMAGE` set to the packaged image ID and a new directory beneath `results/`.

```bash
bash scripts/honua-performance/follow-up/bbox/key-window.sh "$HONUA_IMAGE" results/ogc-key-window
python3 scripts/honua-performance/follow-up/bbox/key_window.py summarize results/ogc-key-window/shareable
```

The second command revalidates the archived blocks and prints the summary. `blocks.json.gz` (4.8 MB of per-request samples and statement snapshots) stays in the result directory.
