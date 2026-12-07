# Native raster block clipping at four concurrent HTTP clients

Advance guarded native clipping to a calibrated run on separate load and service hosts. Across all six matched pairs it reduced four-client p95 for the 256 × 256 export and WCS requests. GeoServer 3.0.1 retained a latency lead on both. The measured gain applies to this native-resolution window. Run resampled, same-block, wide-footprint and partial-coverage controls alongside it before making a broader performance claim.

## Matched local HTTP results

| Product | Server | Complete p95 median [range], ms | Header p95, ms | First payload p95, ms | Successful req/s | MiB/s | MPixel/s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| cog-export/native256 | Honua control | 425.7 [398.2–438.9] | 425.2 | 425.4 | 12.30 | 1.54 | 0.81 |
| cog-export/native256 | Honua guarded | 281.9 [275.5–305.5] | 281.6 | 281.8 | 16.65 | 2.09 | 1.09 |
| cog-export/native256 | GeoServer 3.0.1 | 107.2 [95.9–172.9] | 103.8 | 103.9 | 47.16 | 5.91 | 3.09 |
| wcs/native256 | Honua control | 336.9 [290.7–350.5] | 336.5 | 336.6 | 16.05 | 2.01 | 1.05 |
| wcs/native256 | Honua guarded | 203.4 [174.4–228.4] | 202.8 | 202.9 | 25.43 | 3.19 | 1.67 |
| wcs/native256 | GeoServer 3.0.1 | 109.4 [87.1–144.8] | 106.6 | 106.6 | 44.56 | 5.59 | 2.92 |

On cog-export/native256, the guarded build changed paired p95 by -31.6% (range -36.4% to -27.8%, 6/6 faster) and throughput by +34.9%. The median paired Honua-to-GeoServer p95 ratio was 3.92× for the control and 2.71× for the guarded candidate.

On wcs/native256, the guarded build changed paired p95 by -39.6% (range -49.7% to -26.3%, 6/6 faster) and throughput by +64.6%. The median paired Honua-to-GeoServer p95 ratio was 3.10× for the control and 1.72× for the guarded candidate.

All 1,152 measured requests and 288 warmups passed the source-backed TIFF check. Their per-request timings and sizes are retained. Throughput counts complete, verified responses. [Request data](attempts.csv.gz) · [Per-block timings and I/O](blocks.json.gz) · [Summary and container receipts](summary.json)

## PostGIS work

| Product | Arm | Export SQL ms/request | Metadata SQL ms/request | Export shared hits/request | Export shared reads/request | Parent TOAST hits/request | Guarded export calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| cog-export/native256 | Honua control | 213.65 | 68.81 | 47.0 | 0.0 | 6715.6 | 0/192 |
| cog-export/native256 | Honua guarded | 134.80 | 71.08 | 184.0 | 0.0 | 5813.1 | 192/192 |
| wcs/native256 | Honua control | 218.05 | 0.78 | 47.0 | 0.0 | 15.8 | 0/192 |
| wcs/native256 | Honua guarded | 129.80 | 0.77 | 184.0 | 0.0 | 29.8 | 192/192 |

The recomputed SQL guard admitted 4 of 4 intersecting blocks. Clipping to the two-cell halo narrowed their combined extent from 262,144 to 67,600 stored pixel positions before union. GeoServer served its coverage directly from the GeoTIFF. PostgreSQL statement and relation counters apply to Honua. [Coverage eligibility](clipping.json) · [SQL and relation deltas](blocks.json.gz)

The remaining ImageServer cost includes 71.08 ms per request in raster selection SQL. Its WCS counterpart used 0.77 ms for primary coverage metadata. The parent raster's TOAST relation recorded a median of 5,813 buffer hits per ImageServer request and 30 per WCS request across their respective stages. The selection query reads first-band NoData from the full parent raster. Previous isolated controls attributed 6,504 parent TOAST accesses to the single-band metadata projection and established that the affine and envelope functions read a header slice. Test whether export can omit band NoData from its selection query while preserving selection order, output grid, samples and masks. [Isolated metadata controls](../raster-20261206/primary-metadata/README.md) · [PostGIS source analysis](../raster-20261206/remaining-storage-reads.md) The observed TOAST counters cover the full request and cannot attribute every hit to one statement. [Raster selection query](https://github.com/honua-io/honua-server/blob/6bd8c955089a7dfebf3bf0692c435a55800b48b1/src/Honua.Db/Postgres/Features/Raster/PostgresRasterStore.cs#L188) · [Whole-raster reads](https://github.com/honua-io/honua-server/issues/10508) · [Raster storage layout](https://github.com/honua-io/honua-server/issues/3099)

## Correctness and running binaries

- interior-block-seam returned the source affine grid, mask and all 65,536 valid samples across both Honua builds.
- southeast-source-edge returned the source affine grid, mask and all 65,536 valid samples across both Honua builds.
- southeast-partial-coverage returned the source affine grid, mask and all 16,384 valid samples across both Honua builds. Both masked the other 49,152 cells.

Each running Honua image matched all 224 files in its own Release publish. The two images shared 335 identical .NET runtime files and 161 identical dependency files. Three live PostGIS integration cases passed for the candidate, including valid zero samples, explicit NoData at a block seam, partial coverage and a wholly outside window. [Installed file digests](installations.json.gz) · [Installed coverage receipts](source-receipt.json) · [Source oracles](oracles.json.gz) · [HTTP edge checks](edges.json)

## Measurement design

This replay targets a 256 × 256 pixel window at the source's native resolution. A previous single-connection SQL experiment reduced median query execution time from 179.1 to 115.8 ms when it clipped native PostGIS blocks before mosaicking. The HTTP comparison uses the corrected empty-window revision as its control. The candidate retains the existing TIFF writer, final window clip and frame. It preclips eligible blocks when the source and request share a CRS and resolution, the band is axis-aligned and integer, and its declared NoData matches the stored block header. [SQL pairs and spatial controls](../raster-guarded-native-window-20261206/README.md) · [Honua control](https://github.com/honua-io/honua-server/commit/5703941523ba8a326a1ed1b68f87faf655355110) · [Honua candidate](https://github.com/honua-io/honua-server/commit/6bd8c955089a7dfebf3bf0692c435a55800b48b1)

Honua serves a checksummed unsigned 16-bit source from PostGIS. GeoServer 3.0.1 reads the same file using its GeoTIFF coverage store. The source SHA-256 is `24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b`. The products use the same CRS, affine grid, extent, dimensions, nearest-neighbor interpolation, valid samples and mask. Both Honua builds expose WCS and ImageServer export. The matching GeoServer route uses WCS for both comparisons. The export row measures a TIFF window, including its delivery. COG layout and range-read performance require separate tests. Each measured arm runs alone. Both Honua builds use the same warm PostgreSQL instance in succession. GeoServer has a dedicated database with equal resource limits.

Six repetitions cover every ordering of the three arms. The product order alternates across repetitions. Each block opens four persistent HTTP connections, warms each with two requests, then sends eight measured requests per connection. PostGIS snapshots bracket the measured requests for each Honua block. Three timers capture the complete response headers, first observable payload byte, and complete response. Successful bytes and pixels require a complete TIFF matching the source-verified oracle. Throughput uses elapsed time from the first measured request through the last completion. The p95 in each block uses the nearest rank across its 32 timed requests. The load generator shares the development host with the services, so these figures describe a warm local diagnostic. [Replay and qualification gates](../../../scripts/replay-guarded-raster-export.py)

## Reproduction

Provision the checksummed fixture in the Honua raster service and the pinned GeoServer coverage store. Publish both server revisions with the same .NET, runtime, protocol and store profiles. Use the mixed HTTP image builder from the campaign to package both publishes against one runtime. Allocate four CPUs and 4 GiB to each service and database. Disable Honua exact response caching, set fixed database admission at six, and use the GeoServer allocator and heap settings recorded in the run. The replay validates container identities, release file hashes, allocation, source pixels, masks, SQL calls and clipped geometry. [Image builder](../../../scripts/honua-performance/follow-up/mixed-http/image.sh) · [GeoServer fixture setup](../../../scripts/honua-performance/follow-up/raster-cross-product/run.sh)

Run this publish in each pinned Honua worktree.

```bash
dotnet publish src/Honua.Server/Honua.Server.csproj -c Release -r linux-x64 \
  --self-contained false -m:4 -p:PublishAot=false -p:PublishTrimmed=false \
  -p:HonuaStoreProfile=postgis -p:HonuaProtocolProfile=all \
  -p:HonuaUbuntuRuntimePublish=true -p:HonuaUseSkiaNoDependencies=true \
  -p:NuGetAudit=false -p:RestoreLockedMode=false -o artifacts/perf-managed
```

From the GeoBench checkout, pass both local publish paths and all four running services to the replay.

```bash
with-build-lock uv run --no-project --with rasterio --with numpy \
  python scripts/replay-guarded-raster-export.py \
  --source "$RASTER_SOURCE" --output results/guarded-native-http \
  --baseline "$CONTROL_URL" --baseline-container "$CONTROL_CONTAINER" --baseline-publish "$CONTROL_PUBLISH" \
  --candidate "$CANDIDATE_URL" --candidate-container "$CANDIDATE_CONTAINER" --candidate-publish "$CANDIDATE_PUBLISH" \
  --db "$HONUA_DB_CONTAINER" \
  --geoserver "$GEOSERVER_URL" --geoserver-container "$GEOSERVER_CONTAINER" --geoserver-db "$GEOSERVER_DB_CONTAINER"
```
