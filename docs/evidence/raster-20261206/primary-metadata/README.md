# WCS primary raster metadata on single-band sources

Honua resolves the primary raster before serving WCS DescribeCoverage and GetCoverage. After the export change in `4d0cb9373562`, GetCoverage reads pixels from native raster blocks. The preceding metadata query still asks PostGIS for band 1 NoData and compares it with the NoData of every band. On a single-band raster, that equality is true even when NoData is null. Candidate `9de7bd1a2487` checks the actual band count from the raster header and skips the equality calculation when it is one. Its existing first-band NoData lookup and its zero-band and multiband SQL paths remain in use.

## Paired WCS GetCoverage results

Retain the single-band check. All three pairs reduced overall WCS 1.0 GetCoverage p95 and increased throughput on the native single-band fixture. Median p95 fell from 386.9 to 323.0 ms, and throughput rose from 7.85 to 10.33 responses/s. Primary metadata SQL fell from 100.7 to 36.5 ms per request. Each arm completed all 240 measured requests and every timed response matched its expected TIFF digest. Each pair used two simultaneous clients. All measured requests qualified for the single-band shortcut.

Both managed JIT images used fixed database admission of six and disabled exact response caching. Each application and the shared dedicated PostgreSQL fixture had a 4 CPU and 4 GiB limit. The applications' environment differed only by source revision. Before timing, the oracle checked the entire WCS 1.0 and 2.0.1 DescribeCoverage XML responses across revisions and independently checked all 65,536 output samples and validity bits in each of six WCS 1.0 windows per image, including projected and partially out-of-bounds requests. [Resource settings](resources.json) · [Source verification](oracle.json)

Each value is a median across three blocks with the observed range in parentheses. The last column summarizes changes within each pair. Each block has 80 measured requests across five equally weighted windows. With 16 samples per window, its nearest-rank p95 is the slowest response. The large window improved in two pairs and slowed by 10.4% in the third. The projected control was checked before timing.

| Metric | Baseline | Single-band check | Paired change |
| --- | ---: | ---: | ---: |
| Overall p95, ms | 386.9 (380.1–409.7) | 323.0 (320.5–330.5) | -16.5% (-19.3% to -15.7%) |
| Throughput, responses/s | 7.85 (7.53–7.93) | 10.33 (10.21–10.66) | +31.5% (+28.7% to +41.6%) |
| Small p95, ms | 296.0 (273.6–512.0) | 256.7 (227.8–284.3) | -16.8% (-49.9% to -4.0%) |
| Medium p95, ms | 237.8 (219.2–289.0) | 199.0 (174.5–222.2) | -20.4% (-23.1% to -16.3%) |
| Large p95, ms | 458.2 (410.1–602.4) | 381.2 (337.9–452.7) | -26.3% (-36.7% to +10.4%) |
| Aligned p95, ms | 291.0 (269.3–325.8) | 196.3 (194.4–206.4) | -32.6% (-36.7% to -27.8%) |
| Padded p95, ms | 223.0 (208.5–252.5) | 148.6 (127.1–156.2) | -41.1% (-43.0% to -25.1%) |
| Primary metadata SQL, ms/request | 100.7 (99.5–104.9) | 36.5 (36.0–37.0) | -63.8% (-65.7% to -62.8%) |
| Primary metadata SQL, shared buffer accesses/request | 19,730.0 (19,730.0–19,730.4) | 6,600.0 (6,600.0–6,600.0) | -66.5% (-66.5% to -66.5%) |
| Export SQL, ms/request | 141.0 (139.0–141.1) | 142.9 (138.5–144.2) | +1.4% (-1.8% to +3.7%) |
| Export SQL, shared buffer accesses/request | 45.8 (45.8–55.1) | 45.8 (45.8–45.8) | +0.0% (-16.9% to +0.0%) |
| `raster_data` TOAST accesses/request | 19,496.0 (18,765.0–20,227.0) | 6,916.7 (6,347.4–7,079.4) | -63.7% (-68.6% to -63.1%) |
| `raster_blocks` TOAST accesses/request | 5.2 (5.0–5.3) | 5.5 (5.3–5.5) | +6.5% (-0.2% to +9.7%) |

Each measured request executed the primary metadata statement once and the export statement once. Neither statement read or wrote any temporary blocks. The primary statement's buffer accesses include all relations it reached. The relation-level TOAST counts cover all activity in the observation interval. PostgreSQL shared accesses count both cached page hits and reads. [Per-request and SQL measurements](http-blocks.json.gz) · [Summary](summary.json)

## Isolated PostgreSQL controls

These measurements use one native 7200 × 3600 single-band raster and PostgreSQL 17. Each implementation returned the same complete metadata row. The medians cover four measured rotations after a warmup. A fresh backend includes PostGIS initialization costs. A second rotation used prepared statements on one connection to represent pooling. TOAST accesses count PostgreSQL buffer hits and reads for the source raster relation, so they include repeated visits to cached pages.

| Full metadata implementation | Fresh backend, ms | Pooled backend, ms | Pooled range, ms | Parent TOAST accesses on fresh backend |
| --- | ---: | ---: | ---: | ---: |
| Original query | 336.8 | 114.86 | 97.98–135.78 | 19,490 |
| Single-band check | 277.5 | 37.36 | 32.99–45.82 | 6,504 |
| One materialized `ST_BandMetaData` call | 304.5 | 33.94 | 31.58–48.44 | 6,503 |
| Read one native block's NoData | 269.7 | 1.18 | 1.03–1.27 | 11 |

The selected change uses the raster as the authoritative source and works on data without native block metadata. The faster block query would need evidence of block completeness and freshness for custom and legacy stores. See the SQL inputs and isolated measurements in the [storage experiment](../../wcs-raster-window-20261206/README.md).

The SQL equivalence control covers eleven inputs, including an empty raster, missing NoData, NaN, unequal values, equal values and a difference in only the final band. It compares the first-band NoData and the complete uniformity result with `IS NOT DISTINCT FROM`. The zero-band aggregate remains NULL. The last two columns of the [PostgreSQL output](nodata-semantics.txt) show whether the all-band and single-band alternatives matched the original. Run the [semantic control SQL](nodata-semantics.sql) with `psql -XAt -v ON_ERROR_STOP=1` against PostgreSQL with PostGIS raster enabled.

All ten `PostgresRasterStoreCrudTests` integration tests passed on the candidate in Release. The primary metadata test starts with no raster, inserts a one-band raster with null NoData and then adds a band whose NoData is 255. It verifies that the store returns uniform NoData for the one-band raster and mixed NoData after the update.

## Remaining source reads

The candidate still reads the source raster once for the first band's NoData. The isolated grid-only query matched the original grid fields and took 278.5 ms with 10 source TOAST accesses on a fresh backend. This control omitted both NoData columns. WCS 1.0 and 2.0 use first-band NoData in DescribeCoverage. The raster GetCoverage paths resolve the grid and bands before asking the export store for pixels. A future change could give GetCoverage a narrower metadata contract and recheck both protocol versions, Zarr slices and legacy stores. The 1.18 ms pooled block result assumes that a current native block is available and represents every band’s NoData. Each of these options needs its own endpoint comparison.

## Reproduction

Follow the [fixture and image build instructions](../../../../scripts/honua-performance/follow-up/raster-window/README.md) using `4d0cb9373562d098973dab3d9512f7f77c4d9230` for the baseline and `9de7bd1a24873eeebe93ccb8c6f1ba1a4fb9ddaa` for the candidate. Start both containers under equal limits against one dedicated read-only fixture. The service URL uses hostname `localhost`, as required by the published service's host configuration. Supply source-verified GetCoverage TIFFs from the baseline capture and use a fresh results directory for the paired blocks.

```bash
state="$RASTER_STATE/primary-single-band"
suite=scripts/honua-performance/follow-up/raster-window
mkdir -p "$state"
python3 "$suite/verify_primary.py" --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --source "$GEOBENCH_RASTER_PATH" --output "$state/oracle.json"
python3 "$suite/resources.py" --baseline "$BASELINE_CONTAINER" --candidate "$CANDIDATE_CONTAINER" \
  --db "$DB_CONTAINER" --output "$state/resources.json"
python3 "$suite/replay_http.py" --baseline "$BASELINE_URL" --candidate "$CANDIDATE_URL" \
  --db "$DB_CONTAINER" --capture "$RASTER_STATE/base" --output "$state/paired" --clients 2 --cycles 8 --pairs 3
python3 "$suite/primary_evidence.py" --state "$state" --output "$state/archive"
```

The oracle checks the WCS 1.0 and 2.0 descriptions for the coverage ID, source dimensions and NoData, and compares their full XML digests across images. It compares every sample and validity bit against the source in six 256 × 256 WCS 1.0 exports. Five windows run under two concurrent clients with no think time. The projected window is a correctness control. Each of the six timed blocks has ten warmup requests and eighty measured requests. The driver alternates image order by pair, checks each full TIFF digest and records one primary metadata query and one export query per measured request. The reader can recalculate the summary from the compressed request and SQL evidence with `primary_evidence.py --output DIRECTORY`.
