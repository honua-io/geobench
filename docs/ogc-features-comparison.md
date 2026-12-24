# OGC API Features pilot on AWS

This pilot covered four searches at one concurrency level. The results apply
only to those searches and the setup described below.

In December 2026, ten users repeatedly searched 100,000 points. Honua Server
handled **559 mixed searches per second** and GeoServer handled **224**.
Honua completed more searches per second and had a lower 95th-percentile
response time (p95) in all 20 paired comparisons.

The size of the difference depended on the search. It was smallest for
the area containing just 35 points and largest for the area containing
7,603 points. Only the first 100 matches were returned for larger results.

| Search | Honua searches/s | GeoServer searches/s | Honua p95 (ms) | GeoServer p95 (ms) | Paired rate ratio (range) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Mixed | 558.75 | 223.53 | 24.26 | 80.11 | 2.513× (2.461–2.541×) |
| Small area | 1,998.13 | 1,696.28 | 6.67 | 7.86 | 1.178× (1.176–1.191×) |
| Larger area | 344.29 | 108.12 | 35.61 | 107.77 | 3.184× (3.159–3.262×) |
| Parks | 1,164.99 | 912.49 | 11.03 | 14.44 | 1.277× (1.273–1.301×) |

The first four numbers in each row are medians of five runs. The last column
divides Honua's search rate by GeoServer's within each pair, then takes the
median and range of those five ratios. The range shows the observed spread
across runs. It is not a confidence interval.

The [engineering target](honua-performance-handoff.md) was at least 25%
more searches per second with equal or lower p95 in four of five pairs for
each workload. Mixed, larger area and parks met it in all five pairs.
Small area missed it in all five, with a median gain of 17.8%.

These measurements cover warm, anonymous reads of synthetic points at one
concurrency level on GeoServer 3.0.2 and the Honua build below. They do not
establish maximum capacity or predict results for other data, geographic
distributions, client counts, cold starts, rendering, raster imagery or edits.

## Results for each run

Each pair used a fresh application and database for each product. Honua ran
first in pairs 1, 3 and 5. GeoServer ran first in pairs 2 and 4. The counts
include only valid responses that finished during the 120-second window.

| Search | Pair | Honua count | GeoServer count | Honua /s | GeoServer /s | Honua p95 (ms) | GeoServer p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Mixed | 1 | 67,050 | 27,117 | 558.75 | 225.97 | 24.26 | 78.85 |
| Mixed | 2 | 66,617 | 27,064 | 555.14 | 225.53 | 24.46 | 79.31 |
| Mixed | 3 | 67,889 | 26,778 | 565.74 | 223.15 | 23.95 | 80.26 |
| Mixed | 4 | 68,160 | 26,824 | 568.00 | 223.53 | 23.84 | 80.11 |
| Mixed | 5 | 66,636 | 26,513 | 555.30 | 220.94 | 24.46 | 81.33 |
| Small area | 1 | 238,519 | 200,234 | 1,987.66 | 1,668.62 | 6.72 | 7.98 |
| Small area | 2 | 239,025 | 201,938 | 1,991.88 | 1,682.82 | 6.68 | 7.92 |
| Small area | 3 | 240,260 | 204,291 | 2,002.17 | 1,702.42 | 6.65 | 7.83 |
| Small area | 4 | 239,864 | 203,554 | 1,998.87 | 1,696.28 | 6.67 | 7.85 |
| Small area | 5 | 239,776 | 203,634 | 1,998.13 | 1,696.95 | 6.60 | 7.86 |
| Larger area | 1 | 41,290 | 13,000 | 344.08 | 108.33 | 35.75 | 107.65 |
| Larger area | 2 | 41,315 | 12,975 | 344.29 | 108.12 | 35.61 | 107.77 |
| Larger area | 3 | 41,465 | 12,713 | 345.54 | 105.94 | 35.42 | 110.07 |
| Larger area | 4 | 40,908 | 12,950 | 340.90 | 107.92 | 36.16 | 107.68 |
| Larger area | 5 | 41,382 | 12,984 | 344.85 | 108.20 | 35.51 | 107.80 |
| Parks | 1 | 139,321 | 107,102 | 1,161.01 | 892.52 | 11.09 | 14.68 |
| Parks | 2 | 139,799 | 108,653 | 1,164.99 | 905.44 | 11.07 | 14.53 |
| Parks | 3 | 140,403 | 109,977 | 1,170.03 | 916.48 | 11.02 | 14.36 |
| Parks | 4 | 140,396 | 109,908 | 1,169.97 | 915.90 | 11.02 | 14.31 |
| Parks | 5 | 139,350 | 109,499 | 1,161.25 | 912.49 | 11.03 | 14.44 |

## Test setup

All rows use the [bounded baseline and baseline cache tier](../METHODOLOGY.md#configuration-tiers).
Each application has the same fixed database budget. The warmup allows
database buffers and execution plans to fill. Neither server has a
dedicated external cache. The campaign profile is
`stable-ogc-source-bounded-honua-automatic-bounded-generator-8cpu`.

The [feature campaign guide](feature-campaigns.md) describes the shared
checks. This AWS setup used GeoServer 3.0.2 and a separate load generator
with eight vCPUs. It followed the standard comparison timing of 180 seconds
of warmup and 120 seconds of measurement per workload.

### Machines and resource limits

Two EC2 instances ran Ubuntu 24.04 on x86-64 in the same private subnet in
Stockholm (`eu-north-1`). k6 sent HTTP requests over the private network
from the second machine for all 40 measured windows.

| Machine | Instance | Host capacity | Encrypted gp3 disk |
| --- | --- | --- | ---: |
| Application, PostGIS and controller | `c7i.4xlarge` | 16 vCPUs, 32 GiB | 90 GiB |
| Load generator | `c7i.2xlarge` | 8 vCPUs, 16 GiB | 24 GiB |

The application host reported an Intel Xeon Platinum 8488C, Ubuntu 24.04.5
LTS, Linux `7.0.0-1021-aws`, Docker 29.10.2 and cgroup v2. Only one product
ran at a time. Both used the same placement and limits.

| Process | Logical CPU IDs on its host | CPU limit | Memory limit |
| --- | --- | ---: | ---: |
| Application | `4-5,12-13` | 4 vCPUs | 4 GiB |
| Dedicated PostGIS | `6-7,14-15` | 4 vCPUs | 4 GiB |
| k6 0.54.0 on the load generator | All eight | 8 vCPUs | 4 GiB |

The controller, Docker daemon and containerd used `0-3,8-11` on the
application host. Local k6 ran on those CPUs only during calibration,
with the same 8 vCPU and 4 GiB limits as remote k6.

### Software and database

- **Honua Server 2026.1.1** used [commit 801c51b](https://github.com/honua-io/honua-server/commit/801c51bc1600c0b9473d70ba2921773900d3bc8e)
  and `docker/Dockerfile.aot` with .NET SDK 11.0.101. The Native AOT image
  had a filesystem permission adjustment that left the executable unchanged.
  AWS KMS used the EC2 instance profile. The `automatic-bounded` profile
  allowed six concurrent queries and a pool of 3–6 connections. Adaptive
  concurrency, anonymous pressure admission, per-feature links and response
  caching were off. It ran in Production mode with `HONUA_BENCHMARK_QUIET_LOGS=true`.
  The default and maximum record limits were 1,000 and 10,000.
- **GeoServer 3.0.2** used the stable OGC API Features extension and
  Eclipse Adoptium Java `21.0.12.1+1-LTS` with
  `-Xms2g -Xmx2g -XX:+UseG1GC`. Its PostGIS store used a pool of 3–6
  connections, prepared statements with a limit of 50, exposed primary keys
  and disabled loose bounding boxes. The image had the extension preinstalled,
  no community extensions and `GEOSERVER_CSRF_DISABLED=true`.
- **PostgreSQL 17.5 and PostGIS 3.5.2** used the same image, data and
  indexes for both products. The database allowed 200 connections in total.
  Both applications reached six active source connections in the samples.
  PostgreSQL used 128 MiB of shared buffers, 4 MiB of work memory and
  JIT enabled. The table had a GiST index on `geom` and B-tree indexes on
  the `id` primary key, `category`, `status`, `temperature` and `feature_name`
  (`varchar_pattern_ops`).

### Data and requests

The [generator](../data/small/generate.py) produced 100,000 synthetic
points with seed 42. The [v1 corpus](../config/feature-corpus-v1.json)
uses longitude and latitude in `OGC:CRS84`. Anonymous GETs requested
all ten attributes and geometry with `f=json&limit=100&sortby=id`,
exact `numberMatched` and `Accept-Encoding: identity`. k6 accepted
GeoJSON or JSON, allowed 30 seconds per request and followed no redirects.

| Server | Collection path | First page |
| --- | --- | --- |
| Honua | `/ogc/features/collections/1/items` | `offset=0` |
| GeoServer | `/geoserver/ogc/features/v1/collections/geobench:bench_points/items` | `startIndex=0` |

The mixed test repeated the ten requests in the order below. Attribute
filters used `filter-lang=cql2-text`. The last row ran only as a separate
test. The parks and larger-area queries also ran separately.

| Search | Parameter before URL encoding | Matched | Returned | Requests per cycle |
| --- | --- | ---: | ---: | ---: |
| Larger area | `bbox=137.19,33.19,142.19,38.19` | 7,603 | 100 | 4 |
| Parks | `filter=category = 'park'` | 9,977 | 100 | 3 |
| Temperature | `filter=temperature >= 10 AND temperature <= 20` | 32,108 | 100 | 2 |
| Name prefix | `filter=feature_name LIKE 'feature\_1%'` | 11,112 | 100 | 1 |
| Small area | `bbox=139.565,35.565,139.815,35.815` | 35 | 35 | 0 |

### Timing and response checks

Each stack ran mixed, small area, larger area and parks in that order.
Each workload had 180 seconds of warmup and 120 seconds of measurement.
Ten virtual users ran continuously, each waiting for its response and
checks to finish before sending the next request. The faster server
therefore received more requests in the same time.

- **Throughput** divides valid in-window completions by 120 seconds.
  k6 allowed 35 seconds for outstanding work to finish. The 40 measurement
  windows yielded 4,197,133 on-time responses. Another 410 completed after
  the cutoff and were excluded from rates and latencies.
- **Response time** uses k6's monotonic `feature_latency` from just before
  the request through client validation. Each p95 is the nearest-rank 95th
  percentile for that window. The summary takes the median of five p95s.
  In later runs, `feature_latency` ends when the response arrives, before
  validation. These latencies are not directly comparable with those.
- **Correctness** used PostGIS to compute expected results before timing.
  All ten stacks passed the 11 corpus queries and a reverse-sort probe.
  During measurement, a rotating sample of one request in 100 received
  full checks of IDs, order, attributes, geometry and counts. This covered
  41,949 responses. Other responses were checked for HTTP 200, expected
  encoding, JSON media type and an untruncated body against the preflight
  size. No invalid responses or cancellations were recorded. Sampling
  can miss content errors outside the sample.

### Calibration and review

Two earlier setups stopped before comparison because monitoring increased
Honua's mixed p95 by 31.98% and 5.03%, above the 5% limit. The final setup
used a persistent PostgreSQL monitoring connection and read process
statistics directly from the host every five seconds.

Calibration covered the mixed workload at ten users. Each product ran
three times in each condition. The largest difference between a local
median and its remote baseline was 2.15%. Turning monitoring on locally
changed p95 by −0.80% on Honua and −0.15% on GeoServer. Both products
passed the [5% calibration checks](feature-campaigns.md).

| Product | Local, monitoring off (searches/s, p95 ms) | Local, monitoring on | Separate generator |
| --- | ---: | ---: | ---: |
| Honua | 554.642, 24.577 | 556.500, 24.381 | 562.742, 24.059 |
| GeoServer | 223.475, 80.150 | 223.358, 80.033 | 225.633, 79.230 |

Two follow-up checks flagged monitoring intervals outside the expected
4–6 seconds. The monitor timestamps each sample after waiting for Docker.
The gaps between those timestamps ranged from 3.994 to 6.005 seconds.
Subtracting each sample's recorded collection time gave estimated start
intervals of 4.690–5.001 seconds in the six local calibration windows with
monitoring on and 4.9997–5.0003 seconds in all 40 comparison windows.
All expected samples were present. This check left request timings,
sample selection and pass criteria unchanged.

Recomputing the results from the raw k6 recordings reproduced all 40
measurement rows. The generator's peak sampled CPU utilization was 13.1%
across the 40 measured and six remote calibration windows.

## How to compare a new build

1. Generate the dataset from seed 42 and check the dataset hash below.
   Keep the workload, cache tier, resource limits and application settings
   fixed. Record the image IDs and harness revision for the new run.
2. Calibrate both products with the mixed workload before collecting the
   five pairs. Repeat calibration whenever the monitoring or host setup
   changes. Check the response contract on each fresh stack.
3. Compare the same search within each pair at ten users. Keep other
   client counts, images and workloads in separate tables. Follow the
   [review and promotion process](../published/README.md) for new records.

### Reference run and reproducibility

Run `ogc-aot-20261214-aws-controller` finished at 05:49:47 UTC on
15 December 2026 (14 December in Hawaii). The recorded GeoBench revision
was `e964dbd7ac56682ba67dc1f04f2346e773964341`. It used a private build
based on [86a5966](https://github.com/honua-io/geobench/tree/86a5966e4640f4a0bc2fadcb7aadd75e6acb6d71)
with changes for EC2 workload identity, CPU placement and monitoring.
The workload and validator were unchanged. The private build and raw
request logs are outside this repository. Recreating the environment
requires those changes and the two application images.

The comparison used these workload options. Host addresses, access settings
and the output directory are omitted.

```text
--mode comparison --servers honua geoserver --protocol ogc --corpus v1
--honua-profile automatic-bounded --scenarios mixed:vus:10,bbox-small,bbox-medium,equality
--number-matched-policy Exact --compression identity --generator-cpus 8
--validation-sample-rate 100 --seed 42 --aws-kms-instance-profile
```

The SHA-256 values below identify the original inputs and unredacted
records. Image IDs identify the exact builds used in this run. The campaign
manifest embeds Honua's calibration. The separate `both-calibrations.json`
record binds both products' calibration files to the same test setup.

| Item | SHA-256 |
| --- | --- |
| Honua image | `43357ceeef6ac3513ccc14c2d6c201d843321329d9a004c4ec52d432a27d64f0` |
| GeoServer image | `c57b64db6950d114aee35d5dc922fb7a402b16c417748ef51795e136b755d321` |
| PostGIS image | `01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6` |
| k6 image | `1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755` |
| GeoServer base image | `5a372d4988116e8f62c71ae5ff6eb8d433967697670fb1dec15379bf476721fe` |
| GeoServer OGC API Features extension ZIP | `19f67961262bbd7235b201e8ceb72a53254b53df37f69229395cae2a23b8883e` |
| Dataset | `152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276` |
| Harness content | `be452429066c67c9386a53e7696cfbda3cf51923bb19810a2e0c255fca779fe5` |
| Calibration binding | `a374b3c792a5311fbe6e010190de9ead0d933820c8a7f4da125ebf6d9734e369` |
| `both-calibrations.json` | `acccdfe2166f77b48f8cc7bbcdc9d997d592a83b5a2355e121c093ab25cdbfd5` |
| `calibration-honua.json` | `24a1d15d07cafd4eb8d5a995adb4f7987ce88cdae2d92ae6695d8f31b74fb0a3` |
| `calibration-geoserver.json` | `a89686010aafa7a44b98c90fbe4c9c2e727ebd387e1e750a3f4adb63d77b9dbc` |
| `campaign.json` | `83bbff953e15fc55f2089374e64f49c60ef423fb79389188bab663d5efc99672` |
| `attempts.json` | `d5f2c9321489629f5d406ff0b16b2b23b945ba0193b7805edf4cfe02b0f009c7` |
| `report.json` | `a6a3ec79235d4349fbbde5689ffa57f40aacd4a20c7f121641b7620a436fb5c5` |
