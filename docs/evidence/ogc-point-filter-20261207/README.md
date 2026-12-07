# Exact counts for point viewports

On the 7,603-match Tokyo viewport, a point-specific rectangle test reduced exact-count database execution time in all 36 paired trials. Across the four combinations of ID layout and PostgreSQL plan mode, median reductions ranged from 17.9% to 42.4%. Both predicates returned the expected count and touched the same median number of shared buffers in each combination.

| ID layout | Plan | Current count, ms | Point filter, ms | Median paired change | Median shared buffer hits per query |
| --- | --- | ---: | ---: | ---: | ---: |
| Original | Custom | 8.548 | 7.196 | −17.9% | 2,832 |
| Original | Generic | 10.995 | 7.619 | −32.7% | 2,832 |
| Geographic | Custom | 6.033 | 4.911 | −20.0% | 444 |
| Geographic | Generic | 9.113 | 5.314 | −42.4% | 3,595 |

Applying the same change to the ordered page produced a regression. On original IDs the custom plan switched from a primary-key scan that stopped after finding 100 features (43 shared buffer hits) to a spatial scan and sort (2,832 hits). Median execution rose from 1.374 to 10.239 ms, a median paired increase of 633.5%. On geographic IDs, that same plan switch reduced execution from 40.674 to 7.694 ms. Both custom plans for the world page went from under 1 ms to 88–96 ms. The count-only path merits an HTTP trial. Keep the existing ordered-page predicate.

World exact counts improved in all 36 pairs, with median paired changes of −40.6% to −42.8%. Small and empty counts varied by layout and plan, with all arm medians under 0.18 ms. This measures database execution on a shared host. HTTP throughput, tail latency, and the GeoServer comparison require separate measurements. [All 32 case summaries](summary.csv)

## Query and correctness

The [page query](../../../scripts/honua-performance/follow-up/viewport/ogc-page.sql) and exact count reproduce statements logged by [Honua at 99531f8](https://github.com/honua-io/honua-server/tree/99531f8e44a) in the [OGC HTTP campaign](../ogc-mixed-20261205/README.md). The source trace was `dec05-gs301-v1/pair1-honua/source-query.log`, SHA-256 `33ce8cf581e099df212566a6bb5ec04f443c79c06b7a56ecf9207cf3187a10da`. The runner binds the captured eleven property names and preserves ordering, geometry, JSON projection, page size 100 and zero offset.

The current predicate is `ST_Intersects(geom, envelope)`. The alternative uses the indexed `geom && envelope` test followed by inclusive comparisons of the point's X and Y coordinates to the viewport bounds. The trial covers finite native 2D points in SRID 4326 with non-wrapping, nondegenerate rectangles. Four points just outside the test rectangle passed the index bounding-box test alone. Adding the coordinate checks passed all 19 controls, including corners, edge midpoints, adjacent representable floats, NULL and an empty point.

An independent fixture reader checked the ordered first page of IDs and exact count for small (35), medium (7,603), world (100,000) and empty (0) viewports. Fingerprints of all projected values also agreed between the two statements. Production eligibility requires confirmation of stored geometry type and equivalent coordinate space before applying the point-specific expression.

## Measurement and replay

Each of 32 combinations of viewport, layout, stage and plan mode had one correctness check and one warm-up per arm. Nine consecutive pairs followed with seeded random arm and case order, yielding 576 timed statements. The medians include PostgreSQL output serialization. The paired changes are medians of the nine individual execution-time ratios. Planning times and shared reads appear separately in the CSV. The samples share a host and database instance within each layout.

The database container used one CPU and 1 GiB of memory, PostgreSQL 17.11, PostGIS 3.5.7, 128 MiB shared buffers, 4 MiB work memory, JIT enabled and zero parallel query workers. Image digest was `postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f`. The generated fixture SHA-256 was `152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276`. The geographic-ID rewrite increased total relation size from 38,010,880 to 114,966,528 bytes. Host one-minute load ranged from 30.34 to 31.76.

From the repository root, supply a new output directory. Use the shared build lock on the Honua dev host.

```bash
python3 data/small/generate.py
with-build-lock scripts/honua-performance/follow-up/viewport/run.sh \
  data/small/init.sql results/viewport-point-filter point-filter
```

To verify the recorded plans and regenerate the CSV without a database, run the following from the repository root with the generated fixture present. [Original-ID plans](original.ndjson.gz) · [Geographic-ID plans](geographic.ndjson.gz)

```bash
archive=docs/evidence/ogc-point-filter-20261207
replay=$(mktemp -d)
for layout in original geographic; do
  gzip -dc "$archive/$layout.ndjson.gz" > "$replay/$layout.ndjson"
done
python3 scripts/honua-performance/follow-up/viewport/point-filter.py \
  summarize data/small/init.sql "$replay"
cmp "$replay/summary.csv" "$archive/summary.csv"
```
