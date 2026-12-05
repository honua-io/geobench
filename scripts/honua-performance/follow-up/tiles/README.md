# Sharing work across vector-tile budget retries

This SQL experiment measures a possible change to the storage-mapped vector-tile reader. The released reader constructs a fresh ordered feature selection, projection, original visibility check and MVT aggregate at each pass until a tile fits its byte budget. The full pass retains the published properties. The next pass strips them, and later retries simplify the geometry. The point-column shortcut in the same release already skips redundant point simplifications. [Reader SQL](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.Tiles.cs#L150-L285) · [Budget sequence and visibility fallback](https://github.com/honua-io/honua-server/blob/7c6e6cdf8df38eb8603855fdc6385a801ab754b4/src/Honua.Db/Postgres/Features/FeatureStore/Services/MvtTileBudget.cs#L13-L106)

## Comparisons

- `current` issues the released reader's sequence of SQL aggregates from a PL/pgSQL function.
- `share_all` uses one SQL statement to select, order, project and initially clip once, then lazily encodes each required pass. Two materialized CTEs hold projected geometries and the original MVT clip. Each aggregate explicitly orders by source ID to preserve output order.
- `share_retries` executes the ordinary full pass. On overflow, a second statement uses the same shared geometry preparation beginning at the attribute-stripped pass.
- `share_geometry_retries` runs the ordinary full and attribute-stripped passes. Only if both exceed the budget does a third statement share preparation across geometry simplifications. A separate two-arm run compares this approach to a fresh `current` measurement for each geometry type.

The comparison uses storage SRID 4326, output SRID 3857, WebMercatorQuad tile 14/8192/8192, extent 4096, buffer 256 and a 50,000-feature cap. It retains the finite-geometry predicate, latitude clamp, spatial predicates, projected geometry, attribute selection, fallback to original visible geometry, and published byte budget sequence. The fixture-specific SQL embeds the equivalent `ST_TileEnvelope` coordinate expressions in place of the reader's bound custom-grid envelope, width and tolerance parameters. PL/pgSQL dispatches the queries within a single database connection. The comparison omits Npgsql transfer, pool acquisition, admission, HTTP, concurrent readers and cold-start effects.

The fixture is static. Under PostgreSQL READ COMMITTED, the server's separate commands may see edits committed between passes. A single statement shares one snapshot across all of its retries. An endpoint implementation would need concurrent-edit tests for this difference, together with explicit empty-tile and over-budget refusal tests. Every measured case here has a nonempty accepted pass.

The existing LineString endpoint fixture has 1,000 serrated lines with 320 vertices per line. The new Polygon fixture uses 1,000 valid serrated polygons, with 200 extending outside the tile's western buffer. The four measured cases are the ordinary 100-feature fit, the 1,000-feature fit with a generous budget, the stripped-only fit at the midpoint between full and stripped byte lengths, and a 512,000-byte dense tile that requires geometry simplification. [Original fixtures](../../tiles-outbox/http-fixture.sql) · [Polygon fixture](polygons.sql)

Each scenario has one warm-up comparison and six measured comparisons. The three-arm run tries all six orders. The separate two-arm run alternates the starting arm three times each. The driver rotates the order of the three large-fixture scenarios and runs the 100-feature control separately. The timer encloses the entire arm, including the number of passes required to fit. Hashing, verification and EXPLAIN execute outside that timer. The report's paired percentage takes the median of the six within-block percentage reductions relative to the current arm. Every timed result must match the current arm's expected pass, size and SHA-256. Independent checks compare every one of the seven pass payloads between the two SQL formulations and decode the full and tightly budgeted tile. The line full and tight tiles must also match historical HTTP bodies. [Full HTTP oracle](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/http-combined-20000000.json) · [Tight-budget HTTP oracle](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-tiles-outbox-20261204/http-combined-512000.json)

## Results

Both fixtures first fit the 512,000-byte budget on the fourth pass (8× tolerance). The 1,000 LineStrings went from 320,000 to 2,000 encoded vertices and 704,718 to 24,771 bytes. The 1,000 polygons went from 315,800 to 4,000 vertices, excluding ClosePath commands, and 698,318 to 29,771 bytes. Both retained the entire ordered ID sequence. The full tile included `objectid`, `id` and `label`. Each tight tile retained `objectid`. [Paired timings, payload hashes and plan I/O](../../../../docs/evidence/honua-follow-up-20261205/tiles.json)

The tables give median SQL time in milliseconds. Each percentage is the median paired reduction versus current, followed by the number of faster blocks out of six. Negative percentages mean more SQL time. The two comparison designs used separate baseline measurements.

| Shape | Accepted pass and features | Current ms | Share from full ms | Paired reduction | Share from stripped ms | Paired reduction |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Line | Geometry, 1,000 | 2,944.1 | 2,178.3 | +25.5% (6/6) | 2,240.4 | +25.9% (6/6) |
| Line | Stripped, 1,000 | 404.0 | 242.6 | +40.8% (6/6) | 438.8 | −8.4% (1/6) |
| Line | Full, 1,000 | 218.7 | 249.1 | −7.0% (0/6) | 214.7 | −2.3% (2/6) |
| Line | Full, 100 | 19.6 | 20.5 | −4.6% (2/6) | 19.3 | +2.8% (5/6) |

| Shape | Accepted pass and features | Current ms | Share from geometry ms | Paired reduction |
| --- | --- | ---: | ---: | ---: |
| Polygon | Geometry, 1,000 | 22,546.6 | 16,951.9 | +24.0% (6/6) |
| Polygon | Stripped, 1,000 | 7,443.1 | 7,734.3 | +4.3% (4/6) |
| Polygon | Full, 1,000 | 3,258.8 | 3,357.3 | −15.0% (2/6) |
| Polygon | Full, 100 | 388.3 | 373.9 | +0.6% (4/6) |

Sharing at the outset cost time in all six 1,000-feature full-fit line comparisons. Delaying sharing to the first geometry retry preserves the existing selection and encoding SQL on ordinary full and stripped fits. The controls with identical SQL still varied on this shared host, reaching a 15.0% median paired slowdown in the large polygon full fit.

In the independent dense EXPLAINs, the current passes recorded zero temporary blocks read or written. For the line, sharing from full read/wrote 5,697/3,808 blocks and sharing from stripped used 3,788/3,160. Sharing from geometry on the polygon used 1,890/2,528. PostgreSQL reported 8 KiB blocks on a tmpfs-backed database. Further evaluation needs realistic temporary storage, concurrent requests and endpoint latency. The two single-tile fixtures do not measure the prevalence of deep overflow in a deployment.

## Reproduction

Run from this directory with Docker and Python 3. Use a fresh directory per run. On the shared development machine, reserve the build slot and the campaign's `/tmp/honua-opportunities-20261205-bench.lock` during each run. The isolated PostGIS container has one CPU, 512 MiB of memory, private tmpfs-backed data, 48 MiB of shared buffers and 4 MiB of work memory. The run disables JIT and parallel query. Docker removes the container and its volumes on exit.

```bash
for shape in line polygon; do
  for mode in all geometry; do
    out="/tmp/geobench-tiles-${shape}-${mode}"
    ./run.sh "$out" "$shape" "$mode"
    PYTHONDONTWRITEBYTECODE=1 ./summarize.py "$out" --shape "$shape" --mode "$mode" > "$out/summary.json"
  done
done
```

Each output directory contains the image and database versions, per-pass hashes, every timing block including warm-up, two decoded feature summaries, and JSON EXPLAIN plans for each executed baseline pass and shared statement. Each plan's top node records temporary 8 KiB blocks read and written. For the entire dense request, sum all the executed baseline pass plans for `current`. For each alternative, add its single shared plan to the baseline plans for the passes executed before sharing begins.
