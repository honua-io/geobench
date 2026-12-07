# Prepared plan selection for a source-backed viewport

PostgreSQL chose a generic page plan on the sixth execution of Honua’s captured SQL in each of the three workload histories, on both ID layouts. The separate exact count also switched to a generic plan on its sixth execution whenever the page filled. This gives a reason to test single-scan pages over HTTP. It also exposes a regression from forcing a custom page plan. On original IDs that change cut medium-viewport time by about half. On geographically ordered IDs it more than doubled the time. [All 48 comparisons](summary.csv)

| Medium viewport | Current page and count, ms | Force custom page, ms | Materialize matching IDs, ms | Count over matching keys, ms |
| --- | ---: | ---: | ---: | ---: |
| Original IDs, medium only | 36.19 | 18.02 | 19.71 | 16.67 |
| Geographic IDs, medium only | 29.32 | 62.63 | 18.78 | 19.61 |
| Original IDs, varied windows | 33.76 | 14.11 | 21.58 | 21.68 |
| Geographic IDs, varied windows | 27.37 | 60.54 | 19.02 | 15.68 |

The last column scans matching keys once, computes the exact count with a window function, takes the first 100 keys, then fetches their projected features. It beat the current SQL in all 36 medium-window pairs. Median paired time fell 30–53% across the four rows. For the 35-feature page, the current reader returned the full answer on its first query. Adding the key window increased median paired time by 19–27% across histories and layouts. Empty windows also slowed. The world window improved with a warmed generic plan, while the earlier forced-plan replay found large regressions with a custom plan for materialized IDs. Plan warmup and sparse windows both matter for an HTTP trial. [Forced-plan comparison](../ogc-page-count-20261207/README.md)

## Workload and verification

Each layout ran three independent prepared-statement histories. One repeated the medium window, another repeated the small window, and a sensitivity control shuffled small, medium, world and empty windows each round. The varied control uses equal frequencies. GeoBench’s mixed HTTP scenario has its own request distribution. Each query shape had its own prepared page statement and, where applicable, its own count statement. PostgreSQL used automatic planning except for the page in the forced-custom control. The runner checked each execution’s generic/custom counter delta in the same session.

Eight warmup rounds preceded nine measured rounds. The database timings include PostgreSQL planning, execution and text output serialization. Full pages include the time for the baseline’s conditional second query. Median paired changes use ratios from individual rounds. After timing, an independent seed oracle verified the ordered first-page IDs and exact totals for all 48 combinations. Each combination also matched the baseline digest across every projected feature column. The windows matched 35, 7,603, 100,000 and zero features respectively. All 432 timed pages had the expected number of rows. [Original-ID samples](original.ndjson.gz) · [Geographic-ID samples](geographic.ndjson.gz)

The run used PostgreSQL 17.11, PostGIS 3.5.7, one CPU, 1 GiB RAM, 128 MiB shared buffers, 4 MiB work memory, JIT enabled and zero parallel query workers. The original and geographically rewritten tables and indexes used 38,010,880 and 115,015,680 bytes. The three one-minute host-load samples ranged from 113.61 to 125.01. Absolute times reflect that shared host. The replay measures database time on a static 100,000-row source. An HTTP comparison must also measure source connection waits, feature encoding, concurrency and the driver’s actual prepared-statement history.

## Reproduction

The runner pins the PostGIS image by digest. Generate the fixture, then pass a new output directory.

```bash
python3 data/small/generate.py
with-build-lock scripts/honua-performance/follow-up/viewport/run.sh \
  data/small/init.sql results/viewport-plan-history plan-history
```

To verify the archived data and reproduce the summary without a database connection, use the generated fixture and run the following commands.

```bash
archive=docs/evidence/ogc-plan-history-20261207
replay=$(mktemp -d)
for layout in original geographic; do
  gzip -dc "$archive/$layout.ndjson.gz" > "$replay/$layout.ndjson"
done
python3 scripts/honua-performance/follow-up/viewport/plan-history.py \
  summarize data/small/init.sql "$replay"
cmp "$replay/summary.csv" "$archive/summary.csv"
```
