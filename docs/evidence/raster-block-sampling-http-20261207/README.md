# Resampled raster windows sampled from stored blocks

Sampling stored blocks in the server now covers resampled nearest-neighbour windows as well as native ones. At four clients Honua served all four raster products 9× to 20× faster than its control and 3.2× to 9.5× faster than GeoServer 3.0.1. Honua had higher throughput and lower p95 than GeoServer in all 24 pairs. All 2,304 measured responses and 576 warmups matched the source raster. [Summary and container receipts](summary.json) · [Request data](attempts.csv.gz) · [Per-block timings and SQL counters](blocks.json.gz)

| Product, four clients | Server | Verified req/s, median [range] | p95 ms, median [range] |
| --- | --- | ---: | ---: |
| ImageServer export, native 256 × 256 | Honua control | 27.6 [23.4–30.5] | 185.0 [164.2–226.0] |
| | Honua block sampling | 311.6 [267.4–407.3] | 18.6 [12.7–21.9] |
| | GeoServer 3.0.1 | 66.6 [53.3–84.2] | 80.3 [66.9–281.5] |
| WCS, native 256 × 256 | Honua control | 28.8 [24.1–33.0] | 164.3 [154.0–233.1] |
| | Honua block sampling | 290.7 [208.8–329.7] | 17.6 [15.3–31.1] |
| | GeoServer 3.0.1 | 89.2 [56.7–100.8] | 66.7 [54.4–172.3] |
| ImageServer export, 100 × 100 cells to 512 × 512 | Honua control | 16.0 [12.9–16.5] | 320.5 [269.5–410.5] |
| | Honua block sampling | 294.3 [257.4–347.9] | 19.4 [15.1–24.9] |
| | GeoServer 3.0.1 | 30.5 [28.8–35.1] | 298.5 [179.3–348.9] |
| WCS, 100 × 100 cells to 256 × 256 | Honua control | 34.2 [27.9–35.5] | 181.2 [151.6–199.2] |
| | Honua block sampling | 440.2 [245.3–608.4] | 12.3 [7.5–25.3] |
| | GeoServer 3.0.1 | 66.9 [48.3–95.2] | 161.7 [58.1–262.2] |

| Product | Block sampling over control, throughput per pair | Block sampling over GeoServer, throughput per pair | Highest p95 ratio to GeoServer |
| --- | --- | --- | ---: |
| ImageServer export, native | 12.15×, 13.36×, 9.41×, 12.11×, 11.76×, 11.65× | 6.26×, 4.99×, 3.54×, 5.21×, 5.66×, 3.24× | 0.32 |
| WCS, native | 7.59×, 7.40×, 9.67×, 12.29×, 8.95×, 12.05× | 3.68×, 2.88×, 3.01×, 3.49×, 2.93×, 3.76× | 0.41 |
| ImageServer export, resampled | 18.30×, 18.58×, 21.09×, 19.55×, 19.99×, 20.39× | 9.62×, 10.27×, 10.67×, 8.42×, 9.37×, 8.81× | 0.14 |
| WCS, resampled | 8.78×, 12.29×, 11.37×, 17.14×, 14.11×, 15.05× | 2.58×, 5.46×, 7.74×, 6.65×, 8.94×, 9.30× | 0.44 |

The control ran at about half of GeoServer's throughput on every product in this run, with a median ratio between 0.32 and 0.53.

This is a warm loopback diagnostic on a host shared with the load generator and other work. Every arm ran faster than in [the native-only run](../raster-block-copy-http-20261207/README.md) an hour earlier, so compare arms within a run. The earlier milestone of 63.8 verified rasters/s on a calibrated, separately hosted load generator still needs that run.

## PostGIS work

| Product | Control export SQL, ms/request | Block read SQL, ms/request |
| --- | ---: | ---: |
| ImageServer export, native | 114.35 | 4.42 |
| WCS, native | 110.31 | 4.77 |
| ImageServer export, resampled | 221.31 | 1.78 |
| WCS, resampled | 98.33 | 1.74 |

Every candidate block ran one block read per request and no PostGIS export. Every control block ran one PostGIS export per request. The resampled windows cover 100 × 100 source cells and read fewer blocks than the native windows.

## Correctness

The audit decoded each product from all three servers and compared it with the same window of the source GeoTIFF. The products agree on CRS, affine grid, dimensions, valid samples and mask. Windows across an interior block seam, at the south-east source corner and extending past that corner matched the source on both Honua builds. The last returned its 16,384 valid samples and masked the other 49,152 cells.

Thirty-six PostGIS integration cases passed on the candidate. Ten of them compare the sampled TIFF with the PostGIS pipeline's output for the same request, cell by cell, across block seams, both corners, enlargement by 2.56 and 5.12, different factors per axis, a 3.3× reduction and a quarter-cell offset.

## What changed

The control is Honua Server `5d26b13bed030165d35c8509baaad7ce31d1f712`. The candidate is `62113a08d64fa61a8bddfc316ff7ef1ca4d99256` on branch `perf/raster-managed-native-window`.

For each output cell the candidate takes the stored cell under its centre. It serves an uncompressed, nearest-neighbour, rectangular TIFF window in the coverage CRS from a single north-up integer band with a declared NoData value. It declines, and the PostGIS pipeline answers, when any output centre lies within a millionth of a cell of a source cell edge, when the window covers more than 4,194,304 source or output cells, or when the request, coverage or block layout is anything else. An exact 2× reduction is one such declined case.

The fixture, resource limits, cache and admission settings, run order and load pattern are those of the native-only run.

## Reproduction

Run the replay from the native-only evidence with the two revisions above and `--copied wcs/medium wcs/native256 cog-export/hd512 cog-export/native256`, which requires the candidate to serve every product without the PostGIS export.
