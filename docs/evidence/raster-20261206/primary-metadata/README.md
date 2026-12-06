# WCS primary raster metadata on single-band sources

Honua resolves the primary raster before serving WCS DescribeCoverage and GetCoverage. After the export change in `4d0cb9373562`, GetCoverage reads pixels from native raster blocks. The preceding metadata query still asks PostGIS for band 1 NoData and compares it with the NoData of every band. On a single-band raster, that equality is true even when NoData is null. Candidate `9de7bd1a2487` checks the actual band count from the raster header and skips the equality calculation when it is one. Its existing first-band NoData lookup and its zero-band and multiband SQL paths remain in use.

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
