# Returning a viewport page and exact count from one spatial scan

Materializing the matched IDs reduced medium-viewport SQL time by about 39% on both generic plans. It also helped the custom plan on geographically ordered IDs, where Honua’s current ordered page touched many more buffers. On the original IDs the custom plan was already able to stop early, and materializing IDs increased median paired time by 18%. Those differences and the world-query regressions rule out using this statement for every first page. [All timings and buffer counts](summary.csv)

| Medium viewport, first 100 of 7,603 | Current page + conditional count, ms | Window count, ms | Materialized IDs, ms | Materialized IDs, median paired change | Faster pairs |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original IDs, custom plan | 15.21 | 24.75 | 17.58 | +18.4% | 1/9 |
| Original IDs, generic plan | 32.60 | 27.60 | 20.68 | −39.7% | 9/9 |
| Geographic IDs, custom plan | 58.91 | 20.65 | 12.61 | −78.6% | 9/9 |
| Geographic IDs, generic plan | 29.44 | 24.73 | 17.64 | −39.2% | 9/9 |

The original and geographic custom plans used a median 2,875 and 38,387 shared-buffer hits respectively across the current page and count. Materializing IDs changed those to 3,132 and 842. For the world viewport, the custom-plan medians went from 127 to 492 ms on original IDs and from 130 to 527 ms on geographic IDs. On both layouts the new world query wrote 171 temporary blocks and generated 13 JIT functions. The separate world count generated four. On small and empty viewports the current implementation skips the second query and had the lowest median in every plan/layout combination. [Original-ID plans](original.ndjson.gz) · [Geographic-ID plans](geographic.ndjson.gz)

## Statements and controls

The baseline reproduces the zero-offset, nondistinct source-backed path. It reads a page of up to 100 features and runs a separate exact count only when the page fills. The window query adds `COUNT(*) OVER ()` before ordering and limiting. The materialized-ID query scans the spatial predicate once, counts the qualifying keys, takes the first 100 keys in order and joins those keys back to the source for the full projection. The join relies on a unique, non-null feature ID. All three use the captured property bindings, geometry projection and exact spatial predicate against a static source. [Captured page SQL](../../../scripts/honua-performance/follow-up/viewport/ogc-page.sql) · [Honua source reader](https://github.com/honua-io/honua-server/blob/99531f8e44a/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.cs)

An independent seed reader checked ordered page IDs and exact totals on all 48 combinations of query, viewport, layout and plan mode. The digest of every projected row also matched the baseline. Viewports had 0, 35, 7,603 or 100,000 matches. For a zero-offset empty page, all statements return zero rows and the caller can infer the exact total. Concurrent writes and later pages were outside this experiment.

## Reproduction

The run used PostgreSQL 17.11, PostGIS 3.5.7, one CPU, 1 GiB RAM, 128 MiB shared buffers, 4 MiB work memory, JIT enabled and parallel query workers disabled. The image digest was `postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f`. The 100,000-row fixture SHA-256 was `152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276`. Rewriting IDs geographically increased the total relation size from 38,010,880 to 115,089,408 bytes. One-minute host load across the three observations ranged from 77.87 to 105.22. These are shared-host SQL diagnostics. They do not establish HTTP throughput, p95 or a GeoServer comparison.

One warmup per combination preceded nine randomly ordered, paired triples, yielding 432 timed query trials. Medians include planning, execution and PostgreSQL text output serialization. Paired changes use individual timing ratios. The baseline totals include the separate count whenever it ran. Reproduce from the repository root with a fresh output directory.

```bash
python3 data/small/generate.py
with-build-lock scripts/honua-performance/follow-up/viewport/run.sh \
  data/small/init.sql results/viewport-page-count page-count
```

With the generated fixture in place, verify the archived samples and regenerate the CSV offline.

```bash
archive=docs/evidence/ogc-page-count-20261207
replay=$(mktemp -d)
for layout in original geographic; do
  gzip -dc "$archive/$layout.ndjson.gz" > "$replay/$layout.ndjson"
done
python3 scripts/honua-performance/follow-up/viewport/page-count.py \
  summarize data/small/init.sql "$replay"
cmp "$replay/summary.csv" "$archive/summary.csv"
```
