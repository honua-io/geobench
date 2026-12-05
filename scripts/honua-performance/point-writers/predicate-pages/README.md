# GeoJSON writer cost by attribute filter

Each case uses the first 100 matching points in ID order from the 100,000-feature GeoBench seed, with the default eleven published properties, two timestamp fields and XY geometry. The requests use JSON, omit the expensive count and include collection links. The response from each writer must match the recorded endpoint SHA-256 for that page before any timed run. The oracle hashes the complete parsed response after removing the changing collection timestamp. It also verifies the ordered feature IDs, coordinates and presence of a next link. [Seed generator](../../../../data/small/generate.py) · [Endpoint oracle](../../http-read/verify-pages.py) · [Endpoint fingerprints](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-verified-20261204/page-fingerprints.json)

## Measurements

| Predicate | Matching rows | Baseline bytes/page | Candidate bytes/page | Baseline ms/page | Candidate ms/page | Paired time reduction | Faster pairs |
|---|---:|---:|---:|---:|---:|---:|---:|
| `category = 'park'` | 9,977 | 478,016 | 133,848 | 5.836 | 2.167 | 62.2% | 24/24 |
| `temperature BETWEEN 5 AND 15` | 29,819 | 478,112 | 133,848 | 5.183 | 1.881 | 61.8% | 23/24 |
| `feature_name LIKE 'feature\_987%'` | 111 | 478,136 | 133,848 | 5.415 | 1.865 | 64.2% | 24/24 |

The table gives the median per arm and the median of the percentage time reduction within each pair. Managed allocation fell 72.0% per page in each case and was lower in all 72 pairs. These measurements start after the database has selected 100 matching features.

Each arm processes 150 warmup pages per filter. The 24 measured pairs per filter alternate arm order, rotate the starting filter and average 20 encodes per sample. Workers run sequentially in persistent .NET processes pinned to the same logical CPU with tiered compilation disabled. Elapsed time covers paged feature-to-GeoJSON conversion, collection serialization and ETag computation. Allocation covers managed bytes on the calling thread over the same region. Source-row reads, filter evaluation, link construction, transport and compression are outside the timer. [All paired samples](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/predicate-pages/samples.csv) · [Medians, runtime and assembly hashes](https://github.com/honua-io/geobench/blob/c2de78396d6406074eb3aa6d5348a873cbd746eb/docs/evidence/honua-point-writers-20261204/predicate-pages/summary.json)

The baseline materializes the page's GeoJSON feature models and serializes the collection. The candidate calls its direct writer with paged-feature ID normalization. Each worker uses the production metadata and scalar types relevant to the writer, with its own unchanged published assemblies. Both start from the same prebuilt, immutable feature values. [Baseline handler](https://github.com/honua-io/honua-server/blob/50f4db394ada0525e179295a8ed4205fe253805c/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.cs#L375) · [Candidate handler](https://github.com/honua-io/honua-server/blob/6ec1d2d83f3c0b45c46d6c8dd5cd6d4ac6e8de29/src/Honua.Protocols/OgcApi/Features/OgcFeaturesQueryHandler.cs#L490) · [Managed writer probe](WriterProbe.cs)

## Reproduce

Use Linux, Python 3.11 or newer, and .NET SDK 11.0.100. Prepare the two Linux x64 managed server publishes at the revisions linked above, then run from the GeoBench root. The output directory receives all six response bodies, the CSV and the summary. The command uses the Honua development host's shared build lock. [Managed publish command](../../../../docs/honua-performance.md#reproduce-the-feature-comparison)

```bash
python3 data/small/generate.py
snapshot=c2de78396d6406074eb3aa6d5348a873cbd746eb
fingerprints=artifacts/honua-writer-input/page-fingerprints.json
mkdir -p "$(dirname "$fingerprints")"
curl -fsSLo "$fingerprints" \
  "https://raw.githubusercontent.com/honua-io/geobench/$snapshot/docs/evidence/honua-verified-20261204/page-fingerprints.json"
echo "8899067042ccec7abaf7fb340992ca8643922c2466ad4c9d3f914bdfc57123f8  $fingerprints" | sha256sum -c -
probe=scripts/honua-performance/point-writers/predicate-pages
with-build-lock env DOTNET_BIN="$HOME/.dotnet/dotnet" \
  "$probe/run.sh" "$BASELINE_PUBLISH" "$CANDIDATE_PUBLISH" "$OUTPUT_DIR" "$fingerprints"
```

The runner builds the probe against the candidate DLLs and loads it alongside each publish using that arm's dependency manifest and runtime configuration. The embedded source revisions in the measured OGC API assemblies were `50f4db394a` and `6ec1d2d83f`. [Probe runner](run.sh) · [Pairing and fixture extraction](measure.py)
