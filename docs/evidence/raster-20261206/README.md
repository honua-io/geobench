# Raster performance on aligned source windows

## Sustained results

All ten pairs finished. Both products matched the source grid, values and mask in all 70 paired window audits. Honua passed 27,148 of 27,148 timed attempts. GeoServer passed 134,032 of 134,047, with four failures at one client and eleven at four clients. The higher attempt count reflects a closed-loop schedule in which a client sends its next request when its previous request finishes. Repetitions 1, 3 and 5 passed the full pair gate at one client. Every four-client pair had at least one failure. All fourteen product-by-pressure comparisons therefore withhold their paired latency ratio. [Per-pair measurements and configuration](nearest-qualified-pairs.json)

## Workload and interpretation

The paired campaign compares Honua `9de7bd1` and GeoServer 3.0.1 using a 7,200 × 3,600 single-band UInt16 GeoTIFF. Its SHA-256 is `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. WCS returns 256 × 256 pixels from four source footprints. The export comparison requests three combinations of source footprint and output size through Honua ImageServer and GeoServer WCS 2. Each product has a dedicated database. Honua reads PostGIS raster blocks. GeoServer reads the GeoTIFF through its file reader. Both use four CPUs and a 4 GiB memory limit per server and database. [Configuration and replay commands](../../honua-optimization-campaign.md#overnight-raster-campaign-december-6)

Each concurrency level has five fresh-stack pairs in alternating product order. Each suite rotates through its selected scenarios for a 15-second warmup. k6 then measures each scenario for 30 seconds. Its schedule reserves 60 seconds after each interval to drain in-flight requests before the next scenario starts. An independent preflight compares the fixed output grid, all band samples and validity masks with the input file. Each timed response must return HTTP 200 and a TIFF header with the requested dimensions. WCS also requires a nonempty, non-XML media type. The export workload requires a TIFF media type. The archived failing controls include the 2 × 2 and 600 × 600 WCS windows and ImageServer's default interpolation. [Scaling probes](wcs-scaling-window-probes.json) · [Default interpolation](aligned-default-interpolation.json) · [Striped NoData control](masked-native-control.json)

The latency range spans the eligible repetitions. TTFB is k6's time from sending the request to its first response byte. Checked rasters/s counts deliveries passing the HTTP and format checks. Rates divide completions, including requests that drained after the interval, by the configured 30 seconds. A paired ratio requires matching products, stable configuration and five complete, valid pair reports. A failed suite can invalidate the pair even for a scenario that delivered every requested raster. The JSON retains throughput, bytes, pixels and observed errors for rejected blocks.

PostgreSQL counters span the complete k6 suite, including warmup and drain. A shared-buffer hit counts an access to an already buffered block. PostgreSQL cannot count GeoServer's GeoTIFF file reads. Container device counters and sampled memory provide additional context, subject to Docker's sampling interval and the host page cache.

The request shape changes the observed latency. At four clients, the median block p95 for WCS across all attempts ranged from 174.6 ms on Honua's 16 → 256 window to 274.3 ms on its 384 → 256 window. GeoServer's corresponding observations were 381.9 ms and 144.6 ms. At native resolution (256 → 256), Honua recorded 232.9 ms through WCS and 308.8 ms through ImageServer. The 384 → 256 WCS and 256 → 256 export windows passed every timed check on both products at both pressures.

Across all 40 suite snapshots PostgreSQL recorded zero temporary bytes. Sampled peak server memory ranged from 334 to 440 MiB for Honua and 1,226 to 1,364 MiB for GeoServer. All 20 recorded server containers were running with zero restarts or OOM kills at capture. The suite tables report pixels and bytes for responses passing the timed checks. The request symbol → gives square source footprint and returned grid, in cells per side.

### 1 client

The zero-error column counts repetitions where both products passed every timed check for that window. The eligible column also requires the entire pair report to pass. Durations and checked delivery rates are medians across eligible repetitions. Brackets give the lowest and highest per-block p95.

| Window, cells per side | Source audits passed / planned | Zero-error HTTP pairs / planned | Eligible pairs / planned | Honua p95 ms [range] | GeoServer p95 ms [range] | TTFB p95 ms, H / G | Checked rasters/s, H / G | Median paired H/G p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| WCS 16 → 256 | 5/5 | 4/5 | 3/5 | 125.3 [120.9–145.7] | 117.1 [102.4–120.7] | 124.9 / 115.9 | 9.43 / 11.33 | withheld |
| WCS 100 → 256 | 5/5 | 4/5 | 3/5 | 134.0 [128.9–138.0] | 29.8 [24.9–30.6] | 133.7 / 28.7 | 8.70 / 46.37 | withheld |
| WCS 256 → 256 | 5/5 | 5/5 | 3/5 | 171.7 [161.4–173.5] | 25.0 [21.0–25.7] | 171.4 / 24.0 | 6.90 / 54.47 | withheld |
| WCS 384 → 256 | 5/5 | 5/5 | 3/5 | 198.5 [195.8–209.3] | 43.6 [40.0–43.8] | 198.2 / 42.7 | 5.80 / 28.77 | withheld |
| Export 100 → 256 | 5/5 | 5/5 | 3/5 | 208.8 [193.1–210.1] | 23.5 [21.2–23.9] | 208.6 / 22.5 | 5.60 / 56.57 | withheld |
| Export 100 → 512 | 5/5 | 4/5 | 3/5 | 261.9 [252.1–270.1] | 44.3 [40.1–45.4] | 260.9 / 42.2 | 4.33 / 29.70 | withheld |
| Export 256 → 256 | 5/5 | 5/5 | 3/5 | 240.4 [225.8–248.1] | 21.5 [19.7–23.9] | 240.1 / 20.7 | 4.87 / 61.03 | withheld |

These figures include all recorded attempts, including requests in rejected blocks. Brackets give the range of block p95s. Rates count successful format and dimension checks.

| Window | Honua checked / attempted | GeoServer checked / attempted | Honua attempt p95 ms [range] | GeoServer attempt p95 ms [range] | Attempt TTFB p95 ms, H / G | Checked rasters/s, H / G |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| WCS 16 → 256 | 1,422 / 1,422 | 1,726 / 1,728 | 125.3 [120.9–145.7] | 115.9 [102.4–120.7] | 124.9 / 114.4 | 9.57 / 11.40 |
| WCS 100 → 256 | 1,295 / 1,295 | 7,236 / 7,237 | 134.0 [128.9–138.0] | 29.8 [24.9–30.6] | 133.7 / 28.7 | 8.63 / 46.37 |
| WCS 256 → 256 | 1,037 / 1,037 | 8,550 / 8,550 | 163.8 [160.7–173.5] | 24.5 [20.2–25.7] | 163.3 / 23.5 | 6.90 / 55.43 |
| WCS 384 → 256 | 876 / 876 | 4,413 / 4,413 | 198.5 [187.0–213.2] | 43.6 [39.9–45.8] | 198.2 / 42.7 | 5.80 / 28.77 |
| Export 100 → 256 | 852 / 852 | 8,690 / 8,690 | 208.8 [193.1–212.6] | 23.5 [21.2–24.9] | 208.6 / 22.5 | 5.60 / 56.57 |
| Export 100 → 512 | 661 / 661 | 4,485 / 4,486 | 261.9 [252.1–270.1] | 44.3 [40.1–50.6] | 260.9 / 42.2 | 4.40 / 29.70 |
| Export 256 → 256 | 735 / 735 | 9,089 / 9,089 | 229.7 [221.3–248.1] | 21.5 [19.7–25.9] | 229.3 / 20.7 | 4.87 / 61.03 |

Suite totals include all observed measured windows. PostgreSQL columns give the median across available whole-suite snapshots.

| Server and suite | HTTP blocks / planned | DB receipts / planned | Checked / attempted | Check failures | HTTP failures | Delivered pixels | Delivered body bytes | Median DB blocks hit / read | Median DB temp bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Honua WCS | 5/5 | 5/5 | 4,630 / 4,630 | 0 | 0 | 303,431,680 | 609,057,980 | 8,084,867 / 850 | 0 |
| GeoServer WCS | 5/5 | 5/5 | 21,925 / 21,928 | 3 | 3 | 1,436,876,800 | 3,138,256,487 | 66,455 / 5,724 | 0 |
| Honua Export | 5/5 | 5/5 | 2,248 / 2,248 | 0 | 0 | 277,282,816 | 555,821,552 | 10,392,432 / 72 | 0 |
| GeoServer Export | 5/5 | 5/5 | 22,264 / 22,265 | 1 | 1 | 2,340,880,384 | 5,619,019,138 | 38,227 / 0 | 0 |

### 4 clients

The zero-error column counts repetitions where both products passed every timed check for that window. The eligible column also requires the entire pair report to pass. Durations and checked delivery rates are medians across eligible repetitions. Brackets give the lowest and highest per-block p95.

| Window, cells per side | Source audits passed / planned | Zero-error HTTP pairs / planned | Eligible pairs / planned | Honua p95 ms [range] | GeoServer p95 ms [range] | TTFB p95 ms, H / G | Checked rasters/s, H / G | Median paired H/G p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| WCS 16 → 256 | 5/5 | 1/5 | 0/5 | — | — | — / — | — / — | withheld |
| WCS 100 → 256 | 5/5 | 4/5 | 0/5 | — | — | — / — | — / — | withheld |
| WCS 256 → 256 | 5/5 | 4/5 | 0/5 | — | — | — / — | — / — | withheld |
| WCS 384 → 256 | 5/5 | 5/5 | 0/5 | — | — | — / — | — / — | withheld |
| Export 100 → 256 | 5/5 | 2/5 | 0/5 | — | — | — / — | — / — | withheld |
| Export 100 → 512 | 5/5 | 4/5 | 0/5 | — | — | — / — | — / — | withheld |
| Export 256 → 256 | 5/5 | 5/5 | 0/5 | — | — | — / — | — / — | withheld |

These figures include all recorded attempts, including requests in rejected blocks. Brackets give the range of block p95s. Rates count successful format and dimension checks.

| Window | Honua checked / attempted | GeoServer checked / attempted | Honua attempt p95 ms [range] | GeoServer attempt p95 ms [range] | Attempt TTFB p95 ms, H / G | Checked rasters/s, H / G |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| WCS 16 → 256 | 4,175 / 4,175 | 2,590 / 2,594 | 174.6 [157.6–185.0] | 381.9 [358.7–406.4] | 174.0 / 370.7 | 27.33 / 17.47 |
| WCS 100 → 256 | 3,824 / 3,824 | 14,238 / 14,240 | 188.2 [171.9–207.4] | 77.9 [73.1–88.1] | 187.8 / 76.0 | 25.13 / 97.93 |
| WCS 256 → 256 | 3,101 / 3,101 | 16,605 / 16,606 | 232.9 [214.7–243.9] | 70.5 [63.1–76.8] | 232.3 / 68.4 | 20.40 / 111.47 |
| WCS 384 → 256 | 2,552 / 2,552 | 9,513 / 9,513 | 274.3 [259.0–308.6] | 144.6 [133.9–152.0] | 273.6 / 143.1 | 17.10 / 63.50 |
| Export 100 → 256 | 2,464 / 2,464 | 18,365 / 18,368 | 285.1 [282.2–293.5] | 56.6 [51.7–63.9] | 284.8 / 55.6 | 16.50 / 120.23 |
| Export 100 → 512 | 1,943 / 1,943 | 9,243 / 9,244 | 363.5 [347.1–382.9] | 96.8 [92.6–102.5] | 361.9 / 93.2 | 12.93 / 62.53 |
| Export 256 → 256 | 2,211 / 2,211 | 19,289 / 19,289 | 308.8 [304.4–342.0] | 54.8 [52.3–62.0] | 308.4 / 53.6 | 15.13 / 128.00 |

Suite totals include all observed measured windows. PostgreSQL columns give the median across available whole-suite snapshots.

| Server and suite | HTTP blocks / planned | DB receipts / planned | Checked / attempted | Check failures | HTTP failures | Delivered pixels | Delivered body bytes | Median DB blocks hit / read | Median DB temp bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Honua WCS | 5/5 | 5/5 | 13,652 / 13,652 | 0 | 0 | 894,697,472 | 1,795,865,992 | 22,012,544 / 783 | 0 |
| GeoServer WCS | 5/5 | 5/5 | 42,946 / 42,953 | 7 | 7 | 2,814,509,056 | 6,147,605,088 | 65,347 / 5,724 | 0 |
| Honua Export | 5/5 | 5/5 | 6,618 / 6,618 | 0 | 0 | 815,726,592 | 1,635,149,700 | 30,916,518 / 71 | 0 |
| GeoServer Export | 5/5 | 5/5 | 46,897 / 46,901 | 4 | 4 | 4,890,689,536 | 11,730,124,637 | 37,580 / 0 | 0 |

## GeoServer failure captured during a measured interval

At 15:30:19 UTC on December 6, GeoServer logged `RasterFormatException: (x + width) is outside of Raster` while serving the 100 → 256 WCS scenario in repetition 2 at one client. The stack runs through `BytePackedRaster.createWritableChild`, `ROI.contains`, `WarpOpImage.computeRect` and `TIFFImageWriter.writeTile`, then reaches the WCS GeoTIFF response encoder and OWS exception handler. The k6 scenario recorded one failed request in that interval. The service log and k6 output share no request ID, so the timestamp establishes an interval-level association. The following excerpt omits intervening frames and container prefixes.

```text
06 Dec 15:30:19 ERROR  [geoserver.ows] -
java.awt.image.RasterFormatException: (x + width) is outside of Raster
    at java.desktop/sun.awt.image.BytePackedRaster.createWritableChild(BytePackedRaster.java:1303)
    at org.eclipse.imagen.ROI.contains(ROI.java:290)
    at org.eclipse.imagen.media.warp.WarpOpImage.computeRect(WarpOpImage.java:288)
    at it.geosolutions.imageioimpl.plugins.tiff.TIFFImageWriter.writeTile(TIFFImageWriter.java:1568)
    at org.geoserver.wcs.responses.GeoTIFFCoverageResponseDelegate.encode(GeoTIFFCoverageResponseDelegate.java:116)
06 Dec 15:30:19 WARN   [geoserver.ows] - OWS20SEH: handling org.geoserver.platform.ServiceException:
```

The captured service log is `raster-nearest-qualified-20261206-r2-vu1/diagnostics/geoserver/server.log`, lines 92804–92920 under the local results directory. Log rotation limits the evidence for other failures. For example, the retained GeoServer log for repetition 2 at four clients starts after its WCS suite ended.
