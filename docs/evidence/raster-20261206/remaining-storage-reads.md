# Where windowed WCS reads the source raster

This trace covers bounded, non-inverted WCS GetCoverage on Honua `4d0cb9373562`, PostgreSQL 17 and PostGIS 3.5.7. The fixture is a 7,200 × 3,600, one-band UInt16 raster with NoData 0 and 435 native PostGIS blocks. The original raster has 51,840,000 bytes of samples before storage headers. Honua stores that original out of line with PostgreSQL's EXTERNAL storage strategy. [Raster schema](https://github.com/honua-io/honua-server/blob/4d0cb9373562d098973dab3d9512f7f77c4d9230/src/Honua.Db/Postgres/Migrations/001_CreateRasterTables.sql)

## Public request path

| Stage | Values read | How PostGIS obtains them |
| --- | --- | --- |
| Resolve the primary coverage | Layer, raster ID and attributes, first-band NoData, whether all bands share NoData, affine grid and extent | Two NoData expressions call `ST_BandNoDataValue` on the original raster. Each evaluation requests the full value. The function used for `ST_NumBands`, all six affine getters and `ST_Envelope` read a header slice. |
| Select the native window | Source SRID and cell size for the two-cell margin | Source SRID, scale and skew use header slices. The native block index selects the pixels. |
| Render and encode | Intersecting factor-one blocks, plus their saved NoData | PostGIS restores NoData on the assembled block raster. The subsequent clip, pad and encode read that local window. An empty block intersection does not select the original raster as a fallback. |

Both WCS bindings resolve the primary raster before export. On this fixture its stored-grid extent is valid. The alternative lookup of the extent runs only if the primary metadata omits it. A full-coverage or inverted clip can assemble all native blocks and has a different cost profile. [WCS coverage resolution](https://github.com/honua-io/honua-server/blob/4d0cb9373562d098973dab3d9512f7f77c4d9230/src/Honua.Protocols/OgcClassic/Wcs20/Wcs20Handler.cs#L947) · [Primary metadata](https://github.com/honua-io/honua-server/blob/4d0cb9373562d098973dab3d9512f7f77c4d9230/src/Honua.Db/Postgres/Features/Raster/PostgresRasterStore.cs#L3311) · [Block-window SQL](https://github.com/honua-io/honua-server/blob/4d0cb9373562d098973dab3d9512f7f77c4d9230/src/Honua.Db/Postgres/Features/Raster/RasterBlockSql.cs#L77)

PostGIS 3.5.7 calls `PG_DETOAST_DATUM` on the original argument before reading the selected band's NoData. Header properties and the envelope explicitly request a slice with `PG_DETOAST_DATUM_SLICE`. A full-value request can hit memory-resident TOAST pages, so a shared-buffer hit still carries data-copying work. [Band properties](https://github.com/postgis/postgis/blob/3.5.7/raster/rt_pg/rtpg_band_properties.c#L172) · [Raster properties](https://github.com/postgis/postgis/blob/3.5.7/raster/rt_pg/rtpg_raster_properties.c) · [Envelope](https://github.com/postgis/postgis/blob/3.5.7/raster/rt_pg/rtpg_geometry.c#L61)

## Export plan evidence

These six `EXPLAIN (ANALYZE, BUFFERS)` plans apply the candidate's two single-evaluation barriers to the captured export SQL. Each visits one `raster_data` index row once, with two shared hits at that scan. Each scans the native block index once. The root totals include expression evaluation. All root plans report zero shared reads and zero temporary I/O. These export plans exclude the separate primary metadata query. Reproduce with the [plan experiment](https://github.com/honua-io/geobench/tree/00cc41f/scripts/honua-performance/follow-up/raster-window).

| Window | Native blocks | Shared hits, whole export | Execution, ms |
| --- | ---: | ---: | ---: |
| Small | 1 | 373 | 161.441 |
| Medium | 2 | 377 | 133.998 |
| Large | 12 | 418 | 268.545 |
| Aligned native 256 | 4 | 385 | 155.194 |
| Padded | 1 | 376 | 139.821 |
| Projected | 2 | 284 | 359.853 |

## A separate primary metadata optimization

Migration 009 collects the original bands' NoData into an ordered double-precision array before tiling and copies the same array into every block. The database trigger replaces those rows in the same transaction when the raster changes. A read can select the sorted primary source using the existing ordering, then fetch just one native block's metadata array by source ID and overview factor. The array is a separate column. Reading it does not request the block pixels. [Write path and indexes](https://github.com/honua-io/honua-server/blob/4d0cb9373562d098973dab3d9512f7f77c4d9230/src/Honua.Db/Postgres/Migrations/009_CreateRasterBlocks.sql#L25)

The replacement must retain the first band's SQL NULL and evaluate uniformity with `IS NOT DISTINCT FROM` across ordered values, including SQL NULL and floating-point NaN. Missing or malformed metadata, a source with no bands, and schemas without compatible block storage need the original expressions. Header-derived affine coordinates and extent remain authoritative. Optional, editable footprints cannot establish the same grid or envelope. The controls compare both complete metadata statements on the same fixture separately from export and HTTP timing.

## What the follow-up experiments measured

Reading one block’s saved NoData took a median 1.18 ms on a pooled connection. That path depends on block metadata being current for every source. Honua kept the source raster authoritative and evaluated its first-band NoData once for a single-band coverage. The primary metadata statement fell from 100.7 to 36.5 ms per HTTP request. [Source and block alternatives](primary-metadata/README.md)

WCS GetCoverage only needs the grid at this stage. Fetching those fields directly reduced the next paired measurement from 36.75 to 0.35 ms per metadata lookup. Source TOAST accesses during the whole request fell from 6,673 to 17. DescribeCoverage continued to return the source NoData. [Grid projection and protocol controls](getcoverage-grid/README.md)

The window renderer also paid for PostgreSQL JIT compilation when building a padded output frame. Enumerating the frame bands with PostGIS band metadata improved the isolated mixed-window p95 from 401.7 to 329.5 ms. The exact-frame control skipped the padded canvas. Removing all native blocks in a rolled-back transaction returned zero rows from both versions of the bounded export despite the readable original source. [Frame plans and HTTP trial](../wcs-frame-band-enumeration-20261206/README.md) · [Native-block controls](../wcs-raster-window-20261206/README.md)

ImageServer selects its source before rendering an export. Reading single-band NoData once during selection cut parent TOAST accesses from 19,227 to 6,602 per export and mixed-export p95 from 285.7 to 222.1 ms. The remaining parent read supplies the authoritative NoData value. [Selection query, HTTP replays and multi-band test](imageserver-selection/README.md)
