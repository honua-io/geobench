# Enumerating output bands in the raster frame canvas

This SQL experiment starts from the WCS window export at Honua `4d0cb9373562d098973dab3d9512f7f77c4d9230`. It measures a separate change in the framing step that fills cells outside the transformed window. The current query generates each band number and invokes PostGIS `ST_BandMetadata` for each. The candidate supplies an empty integer array to the function to enumerate all bands at once. It orders by the returned band number and filters the null-band sentinel. Both queries construct the same per-band canvas and restore the source's NoData metadata after merging and clipping.

Reproduce the study on the native raster fixture used for the [WCS window comparison](../wcs-raster-window-20261206/README.md). The inputs contain the actual parameterized SQL emitted by both Honua binaries and the parameters for all six request windows. Use the dedicated database containing the imported coverage.

```bash
suite=scripts/honua-performance/follow-up/raster-window
inputs=docs/evidence/wcs-raster-window-20261206/query-inputs.json.gz
out=results/wcs-canvas-study
mkdir -p "$out"
python3 "$suite/canvas_bands.py" --capture "$inputs" --db "$db" --output "$out/canvas.json"
python3 "$suite/summarize_canvas.py" --input "$out/canvas.json" --output "$out/summary.json"
```

For each shape and connection mode, both statements execute for one warmup pair and three measured pairs. Arm order reverses each round. The fresh-backend mode prepares each statement on a new connection. The pooled mode reuses one warmed connection per shape and forces custom plans throughout. PostgreSQL retains its default JIT setting. EXPLAIN ANALYZE reports planning and execution separately, with BUFFERS enabled and per-node timers disabled. Each arm must reproduce the encoded output digest and eight grid metadata fields from the captured WCS query.

The correctness check also runs each captured canvas and its enclosing frame projection on synthetic multiband data. It compares padded output WKB, per-band NoData, pixel types, first-cell values in the empty canvas and SQL results for absent or malformed data. The malformed inputs additionally exercise the shared PostGIS WKB parser before either canvas can consume them. [Exact test fixtures](../../../scripts/honua-performance/follow-up/raster-window/canvas-semantics.sql)

At `4d0cb93`, `RasterGridFrameSql.BuildCanvasFramedRasterSql` supplies the padding branch of `FrameAlignedRaster`. The WCS window export calls this helper in `PostgresRasterStore`. The map compositor and the numeric and color image-tile expressions call it too. Direct SQL replay here covers the single-coverage export. Exact extent and alignment return the input raster without building the canvas. The independent `FrameAlignedRasterV1` expression is embedded in migration 008 and verified against the installed PostgreSQL function body. The candidate SQL is confined to the runtime helper.

## Source catalog reads on ImageServer

ImageServer export also performs a raster catalog query. At `4d0cb93`, `ImageServerExportHandler` calls `PostgresRasterStore.QueryRastersAsync`, whose projection reads the first band's NoData and checks every source band for uniformity. The primary WCS metadata lookup has its own copy of that expression. Those queries read the original raster, while this experiment enumerates bands on the cropped output raster during framing. An ImageServer comparison needs separate measurements for the catalog lookup and export statement to attribute a change in source TOAST accesses. [Primary WCS metadata measurements](../wcs-raster-window-20261206/README.md#primary-coverage-metadata)
