# Cumulative raster SQL stage timing

On December 6, 2026, the warm full raster row took a median **73.05 ms** for a native 256×256 window and **101.44 ms** to resample 100×100 source cells to 512×512. The largest measured cost changed with the request. Assembling the native block window accounted for **50.77 ms** on the native product. Transforming and framing an already assembled source window accounted for **76.95 ms** on the resampled product. TIFF encoding added about **2 ms** over writing the finished raster as WKB on either product.

| Complete SQL row or within-repetition difference | Native256, WCS and ImageServer | Hd512, ImageServer |
|---|---:|---:|
| Exact full TIFF row | 73.05 (69.89–77.93) | 101.44 (96.24–108.57) |
| Expanded source window alone, WKB row | 49.19 (47.80–80.55) | 21.12 (19.63–21.68) |
| Transform and frame from a stored source window, WKB row | 20.42 (18.89–23.02) | 77.81 (74.18–82.51) |
| Encode a stored finished raster, TIFF row | 2.42 (2.19–3.51) | 3.15 (2.78–4.28) |
| Read the same stored finished raster, WKB row | 0.43 (0.38–0.57) | 0.87 (0.72–0.92) |
| Source assembly difference, full WKB minus frame WKB | 50.77 (46.76–58.55) | 21.85 (13.19–25.49) |
| Framing difference, frame WKB minus staged WKB | 19.91 (18.41–22.59) | 76.95 (73.26–81.64) |
| Encoding difference, staged TIFF minus staged WKB | 2.00 (1.80–3.10) | 2.28 (1.95–3.36) |

Each cell gives the median and observed minimum–maximum in milliseconds over 12 repetitions. Differences use the two measurements from the same repetition. Substituting WKB for TIFF in the entire unstaged query had a wider observed range, −7.66 to +7.87 ms on native and −1.43 to +9.57 ms on hd512.

The native WCS and ImageServer public requests produced identical SQL, binds and 131,546-byte TIFFs. The hd512 TIFF was 525,050 bytes. Every full and staged TIFF matched its corresponding HTTP file byte for byte, and all three matched the hashes from the earlier source-window validation. The three pool-backed public SQL executions took 68.88 ms (WCS native), 74.51 ms (ImageServer native) and 101.60 ms (ImageServer hd512). Each appeared as a named prepared execution. The PostgreSQL duration log does not distinguish the custom and generic plan selected by the application for those executions.

## Where to profile next

On native256, the representative custom plan returned four intersecting blocks in 0.10 ms from the extent index. The aggregate over those blocks finished at 46.51 ms. The SQL unions their rasters and restores NoData before clipping to a 258×258 source window. A bounded follow-up would compare full-block union with clipping each block to the required source window and its halo before union. Check both intersecting edges and NoData against the original product. These measurements include the aggregate's child work and raster access, so they do not give an isolated time for the union function.

On hd512 the index returned two blocks in 0.09 ms and their aggregate finished at 20.04 ms. The input to the remaining frame was 102×102. The plan reached the output canvas/union/clip branch, where the `frame_clipped` subquery finished at 62.31 ms and its aggregate at 38.07 ms. Those times are inclusive. The 76.95 ms paired difference covers the grid transform and all subsequent framing together. A direct grid-aligned crop of the transformed coverage, preserving missing pixels and band metadata, is a candidate for an equivalence check on this case.

The 244 archived plans each returned one row, with zero shared block reads, temporary blocks spilled or JIT functions. The representative full custom and generic plans had root costs of 425.81 and 510.47 against a JIT threshold of 100,000. With JIT disabled locally, the six-repetition full-row medians were 74.43 ms native and 103.45 ms hd512. The single-client SQL timings quantify work inside the database. The comparative HTTP header timings also include service-side processing and queueing. [HTTP header and body intervals](../raster-cumulative-20261206/latency-breakdown.md).

## Method

The profiler reads the three previously source-verified public requests on cumulative Honua `e13ab22dfe821bf6a01a80961cd8fbd249e09e7e`. They cover WCS native256, ImageServer native256, and ImageServer hd512 with explicit nearest-neighbor interpolation. Native256 uses 256×256 source pixels. The 512×512 product uses 100×100 source pixels. The source is the retained 7200×3600, one-band UInt16 PostGIS coverage with NoData 0, EPSG:4326 and SHA-256 `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. The app and dedicated database each have 4 CPUs and 4 GiB. The HTTP comparison and its source checks document the cache, admission and fixture details. [HTTP comparison and pixel oracles](../raster-cumulative-20261206/README.md).

During a dedicated fleet slot, PostgreSQL records the raster SQL and binds for each serial public request. All three complete HTTP TIFFs must reproduce their prior source-verified SHA-256. The profiler restores the database's effective logging value and preexisting `ALTER SYSTEM` override before any plan sampling. It uses one retained SQL backend per unique statement and bind vector. Identical statements and binds share one replay.

| SQL control | Work performed in the timed statement |
|---|---|
| Full TIFF | Exact public SQL. Returns the TIFF plus width, height, CRS, band count and four bounds. |
| Full WKB | Same source and output framing. Returns all pixels in PostGIS raster WKB plus the same eight metadata values. |
| Source WKB | Native block selection, union, NoData restoration and clipping at the expanded source window boundary. Returns all source-window pixels and its eight metadata values. |
| Frame WKB | Starts from a preassembled source-window raster in a session-local table. Runs the original output-grid transform, framing and full-row WKB projection. |
| Staged TIFF | Starts from the finished raster in a session-local table. Runs the original TIFF and metadata projection. |
| Staged WKB | Reads the same finished raster. Returns its full WKB and metadata, bounding the cost of reading and projecting the staged row. |

Both temp tables use uncompressed external TOAST storage and hold exactly one row. The full and staged TIFF signatures must match each other and the HTTP bytes. Full WKB, frame WKB and staged WKB must also match on every byte and metadata value. Each stage is an independently executable query, with different planner estimates, storage and representation costs. Subtracting two measurements estimates the incremental cost of that change, and their durations can overlap.

Every sample records `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) EXECUTE` for the entire row. This evaluates SQL expressions and skips the client transfer of the projected data. The timing column uses PostgreSQL `Execution Time`. The full plans also retain custom planning time, buffers and JIT properties. Each arm warms up once in each setting. Under the fixture's JIT setting, 12 measured repetitions rotate the six arms through every position twice and reverse order in the second cycle. A six-repetition session-local JIT-off control follows. Timing-on custom and generic full-query plans are single diagnostic observations. The first logged public statement also includes protocol processing. These direct SQL probes run one client in a retained backend and do not reproduce four-client HTTP concurrency, request scheduling, other service queries or cold storage.

## Reproduction

Run from the GeoBench root against an exclusive, dedicated fixture carrying the pinned source and revision. Pass the Honua service URL and the container names for its app and database. The DB account must be allowed to change and reload PostgreSQL duration logging. The profiler leaves the services running and rolls back its temporary data and local settings at the end of each session.

```bash
with-build-lock python3 scripts/honua-performance/follow-up/raster-window/stage-attribution.py \
  --db "$RASTER_DB_CONTAINER" --server "$HONUA_CONTAINER" --base "$HONUA_URL" \
  --output results/cumulative-raster-stages
```

[Exact public SQL, request parameters and payload hashes](public-sql.json.gz). [All per-attempt physical plans, stage SQL and signatures](replays.json.gz). [Versions, resource allocation, timing ranges and logging restoration](run.json).
