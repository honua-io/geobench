# A bounded ID probe for first-page point viewports

This PostgreSQL experiment compares three query shapes for an OGC point
viewport with a numeric primary key, ascending ID order, offset zero and a
requested page size of 100. Each query returns at most 101 rows so Honua can
determine whether another page exists.

| Query | How it finds the first 101 matching IDs |
| --- | --- |
| Current | Filter with `ST_Intersects`, then order and limit. PostgreSQL can use either a spatial lookup and sort or an ordered primary-key scan. |
| Bounded probe (`candidate`) | Test the first 2,048 existing IDs. If they contain 101 matches, return those first 101. Otherwise search the full spatial window and sort by ID. The materialized prefix and both branches share a statement snapshot. |
| Spatial control (`spatial`) | Always search the full spatial window, then sort by ID. As in the bounded probe's fallback, the expression `id::bigint + 0` preserves ascending integer-key order while preventing PostgreSQL from treating the primary-key index order as the sort order. The planner still chooses the underlying access method. |

All three queries apply the same geometry test, page-before-projection,
canonical record JSON, and X/Y extraction. The current query reconstructs the
merged Honua reader at `7c6e6cdf8df38eb8603855fdc6385a801ab754b4`.
The fixture exposes eleven scalar fields, a numeric public feature ID that
defaults to its storage key, and a two-dimensional geometry.
[`RawPoint.cs`](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.RawPoint.cs)
[`Paging.cs`](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.Paging.cs)
[`Planner.cs`](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.Planner.cs)

## Results

All 192 ordered query results agreed across the three SQL shapes and two plan
modes on both ID layouts. The fixture oracle independently checked the returned
IDs, coordinates and selected property values. All 1,728 measured plans
returned the expected row count and accessed warm shared buffers. Each automatic
statement had switched to a generic plan before its first measured iteration.
[Paired SQL results (viewport.csv)](https://github.com/honua-io/geobench/pull/60#issuecomment-7444243427)

| ID layout | Window width | Current, ms | Bounded, ms | Spatial control, ms | Median paired change, bounded vs current | Shared buffer hits, current → bounded |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Original | 0.1° | 0.137 | 1.258 | 0.148 | +836.5% | 10 → 78 |
| Original | 5° | 10.348 | 1.543 | 10.695 | −85.3% | 2,831 → 47 |
| Original | 30° | 14.696 | 1.261 | 15.887 | −91.5% | 3,042 → 29 |
| Original | Empty | 0.041 | 1.086 | 0.053 | +2,407.9% | 1 → 69 |
| Geographic | 0.1° | 0.137 | 1.476 | 0.147 | +910.7% | 13 → 1,095 |
| Geographic | 5° | 9.604 | 11.022 | 9.919 | +20.9% | 3,972 → 5,054 |
| Geographic | 30° | 14.643 | 17.478 | 15.381 | +18.6% | 6,691 → 7,773 |
| Geographic | Empty | 0.038 | 1.321 | 0.044 | +3,451.9% | 1 → 1,083 |

This table uses automatic planning. The prefix filled the 101-row page early
for every original-ID 5° and 30° query, winning all 90 pairs. It failed to
fill the page on every geographic-ID window. On that layout, the index pages
and scattered heap fetches needed for the prefix added 1,082 buffer hits to
the spatial control in each width group's median. The geographic rewrite
also increased the table and index footprint from 38.0 MB to 115.0 MB.
The spatial-only control took 3.7–7.1% longer than current on the 5° and
30° queries under automatic planning across both layouts.

The existing forced-custom query on original IDs reached a median of 1.105 ms
at 5° and 0.934 ms at 30°. The bounded custom plan took 17.279 and 16.948 ms
at the same 47 and 29 median buffer hits. All 90 bounded custom plans compiled
33 JIT functions apiece. The current custom plans compiled zero. At 5°, the
bounded plans had estimated costs of 102,744–104,939 against 19,346–20,062 for
current. On geographic IDs, bounded custom took 25.693 vs 17.314 ms at 5°
and 29.495 vs 17.333 ms at 30°. The forced-custom spatial control helped at
5° on that layout (7.314 ms) but took 32.646 ms at 30°.

Toggling JIT on the original fixture isolated the compilation cost. At 5° the
bounded custom query took 41.346 ms with JIT enabled and 3.039 ms with JIT
disabled, with a median 38.307 ms spent compiling. At 30° it took 37.696 and
2.472 ms, including 35.087 ms of compilation when enabled. Both settings used
47 median buffer hits at 5° and 29 at 30°. The current custom query compiled
zero functions with the same `jit_above_cost=100000` threshold and still ran
faster with JIT disabled, at 2.533 ms for 5° and 2.125 ms for 30°. Each
median covers 35 observations. This separate replay used a fresh copy of the
same fixture, node timing enabled and a one-minute host load of 19.28–16.49.
Its timings support comparisons within that replay.
[Controlled JIT results (viewport-jit.csv)](https://github.com/honua-io/geobench/pull/60#issuecomment-7444243427)

A cheap predictor of early-page density would be worth measuring before any
server change. A gated trial should compare against the existing custom plan
on positive windows, retain the default plan on sparse and geographic cases,
and include the cost of deciding. Window size alone did not predict a win.
In 4,000 shifted boxes from the mixed-workload generator the first 2,048 IDs
held 101 matches in 2,062 boxes in seed order and zero boxes in geographic
order. The 30° cases extend beyond the workload's 10.5° maximum.
[Workload coverage](../../../../docs/honua-performance-follow-up.md)

These results measure single-session database execution with warm buffers.
Offered load, connection pool waiting and HTTP response time require a separate
server trial.

## Reproduce

Generate the deterministic small fixture and pass its path and a new results
directory name to the probe. The runner creates that directory exclusively.
On the shared Honua development host, prefix the runner invocation with
`with-build-lock` to acquire the shared build slot.

```bash
python3 data/small/generate.py
scripts/honua-performance/follow-up/viewport/run.sh \
  data/small/init.sql /tmp/honua-viewport-replay
```

The runner pins the PostgreSQL/PostGIS image by digest and starts a
network-isolated container with one CPU, a 1 GiB memory limit and a private
tmpfs database. The original database uses the generated 100,000 points. A clone
rewrites every numeric ID in longitude/latitude order using the two updates and
vacuum/analyze used by the earlier HTTP campaign. These layouts have different
physical relation and index sizes after the updates.

The windows use widths of 0.1°, 5° and 30° at five reference cities, plus an
empty polar window. Each layout has a fresh connection and six independent
prepared statement histories, one per query and plan mode. PostgreSQL automatic
and forced-custom planning both use zero parallel workers. Every round shuffles
windows and the six arms within each window with seed `49162 + round`. Two
warm-up rounds precede nine measured rounds. The probe collects
`EXPLAIN (ANALYZE, BUFFERS, SERIALIZE TEXT, TIMING OFF, FORMAT JSON)` and
records PostgreSQL's actual choice of custom or generic plans.

The runner also reproduces a focused JIT comparison on the original fixture.
It forces custom planning on the current and bounded shapes, timing each with
JIT enabled and disabled for all five cities at 5° and 30°. One warm-up round
precedes seven measured rounds with shuffled arms and windows. This pass uses
`TIMING ON` to capture PostgreSQL's JIT phase timings. Results are in
`jit-summary.csv`, and `jit.ndjson` contains the full plans.

The generated `summary.csv` aggregates window-round pairs by width, layout,
planner setting and query pair. Median execution includes output serialization.
Planning is recorded separately. Block counts sum shared buffer hits and reads
at the root plan node. A block may be touched repeatedly. The paired percentage
is the median of individual relative changes. The generated `cases.csv` contains
per-case medians, executed index paths, the number of generic plans in nine
rounds, and page row counts. The raw output directory also contains full JSON
plans and independently queried result rows, environment metadata, host load and
the generated SQL.

The evidence run used PostgreSQL 17.5, PostGIS 3.5.2, 128 MB of shared buffers,
4 MB work memory and JIT enabled. Other work shared the host during the replay.
The recorded one-minute system load fell from 13.15 to 8.06. In the chosen
output directory, `original.ndjson` and `geographic.ndjson` contain full plans
and query results. `benchmark.sql`, `environment.txt` and `host-load.txt`
record the SQL, fixture checksum, relation sizes, workload settings and host
load. The archived `viewport.csv` is a copy of the generated `summary.csv`.
[Paired SQL results (viewport.csv)](https://github.com/honua-io/geobench/pull/60#issuecomment-7444243427)

## Point-coordinate filter replay

The optional `point-filter` mode replays the captured OGC page and exact count
against inclusive coordinate checks for a native point rectangle. The evidence
includes both ID layouts, boundary controls, raw plans and replay instructions.
[Exact counts for point viewports](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-point-filter-20261207/README.md)

The `page-count` mode compares single-scan pages against the existing page
and conditional exact count under forced plans. The `plan-history` mode
tracks which plans PostgreSQL selects as it repeatedly executes those
queries against small, medium and varied windows.
[Page and count timings](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-page-count-20261207/README.md) ·
[Prepared plan histories](https://github.com/honua-io/geobench/blob/db1af7979ecb26f1248b45965002ff758537d263/docs/evidence/ogc-plan-history-20261207/README.md)
