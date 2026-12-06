# Cumulative Honua and GeoServer numeric TIFF comparison

Honua `e13ab22dfe82` and GeoServer 3.0.1 passed 2,048/2,048 measured requests and 320/320 warm requests. 8/8 product/pressure cells qualified across 4 paired repeats. Both applications and their dedicated database containers received 4 CPUs and 4 GiB apiece. Each product has an independent comparison against samples, mask, CRS, geotransform and dimensions from the 0.05° UInt16 source. Each endpoint also passed a separate 64×64 native-window check. All TIFFs use nearest-neighbor interpolation and NoData 0.

GeoServer completed more verified requests per second in all 32 paired blocks. It also had a lower full-body p95 in all four repetitions for seven of the eight cells. Four-client WCS medium split two to two, with paired Honua/GeoServer p95 ratios from 0.54 to 1.39. The largest one-client p95 ratio occurred on native256 export, where median block p95 was 135.8 ms for Honua and 29.2 ms for GeoServer.

The p95 column reports full-body latency in milliseconds. The rate column counts verified responses over the wall time of the whole block. Values show the median and range of four block statistics. H/G uses the median of the four within-repeat ratios. A ratio below one indicates lower Honua latency. In a block of 32 measured requests, nearest-rank p95 is the second largest. Each compressed CSV row contains the elapsed time to completed response headers and full body. Start/end timestamps are relative to that block’s first warm request. All windows are measured on a single host.

| Product | Clients | Passed / attempted H · G | p95 ms H · G | Successful req/s H · G | Median paired H/G p95 |
|---|---:|---|---|---|---:|
| wcs/medium | 1 | 128/128 · 128/128 | 59.6 (56.2–60.9) · 33.4 (20.7–42.4) | 18.9 (17.7–19.2) · 41.4 (30.3–57.9) | 1.82× |
| wcs/medium | 4 | 128/128 · 128/128 | 82.2 (70.1–90.2) · 75.6 (65.0–159.7) | 53.0 (50.9–62.4) · 92.3 (84.6–104.8) | 0.98× |
| wcs/native256 | 1 | 128/128 · 128/128 | 94.1 (91.8–165.1) · 33.1 (21.9–41.9) | 11.7 (10.8–12.5) · 43.3 (34.7–57.6) | 3.69× |
| wcs/native256 | 4 | 128/128 · 128/128 | 119.0 (113.3–258.3) · 67.5 (54.2–88.4) | 36.7 (23.6–38.5) · 100.5 (74.2–127.2) | 2.03× |
| cog-export/hd512 | 1 | 128/128 · 128/128 | 158.4 (146.8–171.4) · 57.8 (47.9–75.2) | 6.9 (6.6–7.1) · 24.1 (21.6–26.4) | 2.92× |
| cog-export/hd512 | 4 | 128/128 · 128/128 | 235.1 (206.7–267.5) · 177.5 (118.2–210.1) | 18.8 (17.3–21.1) · 43.6 (38.6–49.3) | 1.33× |
| cog-export/native256 | 1 | 128/128 · 128/128 | 135.8 (120.3–155.2) · 29.2 (26.1–41.2) | 8.4 (8.1–8.8) · 50.9 (32.9–55.6) | 4.50× |
| cog-export/native256 | 4 | 128/128 · 128/128 | 176.1 (169.9–185.1) · 68.3 (40.6–84.4) | 25.6 (24.1–25.7) · 102.0 (79.8–139.9) | 2.78× |

Honua served the WCS rows through WCS 1.0 and the export rows through ImageServer exportImage. GeoServer served all four with WCS 2.0.1. Both applications received identical fixed source bounds and output dimensions. The WCS medium and export hd512 rows read 100×100 source cells to produce 256×256 and 512×512 TIFFs, respectively. Both native256 rows preserve all 256×256 cells.

The source SHA-256 is `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. Honua read the retained native-block PostGIS coverage. GeoServer 3.0.1 read its own file-backed GeoTIFF. Each client warmed its own persistent HTTP/1.1 connection with two requests before measurement. Arm order was balanced within every cell, and pressure and product order rotated. The two environments had different initial warm-page histories. This evidence describes repeated fixed-window bursts with exact response caching disabled. The independent k6 campaign measures sustained traffic.

[Reproduction and client methodology](../../../scripts/honua-performance/follow-up/raster-cross-product/README.md). [Per-product source checks](oracles.json). [All 64 measured blocks](blocks.json). [Paired summaries, provenance and resource settings](summary.json). [All warm and timed requests](attempts.csv.gz).
