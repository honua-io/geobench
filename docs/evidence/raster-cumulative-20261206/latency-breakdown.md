# Where the remaining native256 and hd512 latency occurs

In all 24 paired blocks, at least 99.965% of Honua's full-body p95 gap to GeoServer was already present when the client finished reading the response headers. Honua finished reading the remaining body faster in 23 of the 24 pairs. The exception was 0.022 ms. These rows cover 1,536 verified requests to Honua `e13ab22dfe82` and GeoServer 3.0.1 on the same host. [Campaign configuration](README.md) · [Request timings](attempts.csv.gz)

Positive differences mean Honua took longer. Each row has four paired repeats. The two median columns summarize each quantity separately. The last column gives the smallest and largest within-pair ratios of the header gap to the full-body gap. A value above 100% means the faster remaining body read on Honua narrowed the gap.

| Product | Clients | Median full-body p95 gap (ms) | Median gap at completed headers (ms) | Remaining body gap by repeat 1–4 (ms) | Gap present at headers |
|---|---:|---:|---:|---|---|
| WCS native256 | 1 | 67.71 | 68.07 | −0.826, −0.451, −0.270, −0.755 | 100.39–101.34% |
| WCS native256 | 4 | 58.30 | 58.68 | −0.501, −0.541, +0.022, −0.788 | 99.97–101.53% |
| ImageServer export native256 | 1 | 106.87 | 107.32 | −0.924, −1.154, −0.513, −0.394 | 100.38–101.23% |
| ImageServer export native256 | 4 | 113.51 | 113.96 | −0.159, −1.937, −0.732, −25.880 | 100.16–119.78% |
| ImageServer export hd512 | 1 | 103.91 | 105.48 | −2.153, −1.696, −1.806, −0.997 | 101.01–102.24% |
| ImageServer export hd512 | 4 | 59.61 | 61.12 | −2.282, −0.579, −0.734, −1.932 | 100.59–104.93% |

For each server, product, client count and repeat, sort the 32 measured requests by `total_ns` and take the 31st (nearest-rank p95). For this **same request**, the two elapsed intervals are `headers_ns` and `total_ns - headers_ns`. Subtract GeoServer's two intervals from Honua's corresponding intervals within the paired repeat. Their sum equals the full-body p95 gap for that repeat. The largest body effect occurred on the fourth four-client native export pair. GeoServer took 26.175 ms to finish reading its tail response after headers, while Honua took 0.294 ms. [Client timer boundaries](../../../scripts/replay-raster-products.py#L134-L151)

The native256 TIFF payload was 131,546 bytes on Honua and 131,468 on GeoServer on both routes, a 78-byte difference. Honua's hd512 TIFF was 525,050 bytes, 139,186 bytes (21.0%) smaller than GeoServer's 664,236. Every measured payload matched its arm's verified TIFF digest. Independent decoding recovered the expected source samples, validity mask, dimensions and geotransform from both products. Byte counts cover the response body under identity HTTP encoding. GeoServer served both product types through WCS. [Source and payload checks](oracles.json)

## Next profiling target

Profile the cumulative Honua native256 raster export SQL, measuring the block selection, mosaic and framing work separately from the final TIFF encoding with `ST_AsGDALRaster`. Native256 has an unscaled grid, nearly equal response sizes and a repeatable header gap on both public routes. An earlier Honua build with the same canvas optimization spent a median 79.1 ms in the pooled export statement for a different aligned 256×256 window. Across three two-client WCS blocks covering five shapes, its export statement consumed 92.2–97.9 ms/request without temporary block I/O. That evidence identifies a specific statement worth measuring on the cumulative build. Attribution to individual stages requires a trace on the cumulative build. [Honua export source](https://github.com/honua-io/honua-server/blob/e13ab22dfe821bf6a01a80961cd8fbd249e09e7e/src/Honua.Db/Postgres/Features/Raster/PostgresRasterStore.cs#L842-L889) · [Recorded SQL and HTTP measurements](https://github.com/honua-io/geobench/blob/8542f6bb0fe8a1f82d8fb460d2d576cca6cff742/docs/evidence/wcs-frame-band-enumeration-20261206/README.md)

The client timestamp follows complete header parsing. It includes request transmission, server queuing and execution, transport and client scheduling. Some body bytes may already be buffered at that point. The replay did not timestamp the first response byte or collect per-stage server spans. Its four short repeats used warmed connections, with a retained Honua PostGIS coverage and a separately provisioned file-backed GeoServer coverage. These measurements describe that fixed-window configuration. [Block records](blocks.json) · [Resource and workload receipt](summary.json)
