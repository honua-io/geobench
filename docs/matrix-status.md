# GeoBench Matrix Status

Current and historical matrix status. There is no current publishable two-server matrix. The April 28,
2026 run is superseded: its harness let Honua leave out page totals that GeoServer counts for every page,
so its `attribute-filter`, `spatial-bbox`, `concurrent`, `wfs-getfeature` and `wfs-filtered` rows are
diagnostic (`omitted_totals`), not wins. The run's metadata is not in this repository, so its other rows
are superseded as well. A rerun with exact counts is pending.

## Superseded Two-Server Run

| Family | Rows | Servers | Status | Report | Notes |
| --- | --- | --- | --- | --- | --- |
| Full two-server headline matrix | `attribute-filter`, `spatial-bbox`, `concurrent`, `wms-getmap`, `wms-reprojection`, `wfs-getfeature`, `wfs-filtered`, `wms-getfeatureinfo`, `wms-filtered`, `geoservices-query`, `geoservices-export`, `geoservices-identify` | Honua, GeoServer where supported | Superseded | `results/20260428-192053/report.md` | Honua omitted page totals. Strict bounded DB profile: Honua `6/6/3`, GeoServer `6/3`. GeoServer has no comparable `geoservices-export` row |
| Loss/action ledger | Full two-server headline matrix | Honua vs GeoServer | Superseded | `results/20260428-192053/loss-ledger-final/loss-ledger.md` | Made before the ledger treated omitted totals as diagnostic, so it does not show whether Honua lost a comparable row |

## Historical Reports

The reports below are prior artifacts from earlier rerun campaigns. Keep them for regression
context only. From March 29, 2026 the harness set Honua's omitting count policies, and these entries
do not record which policy each run used. Their OGC API Features and WFS rows are therefore not
evidence of a Honua win.

## Earlier Reports

| Family | Row | Servers | Status | Report | Notes |
| --- | --- | --- | --- | --- | --- |
| Common Standards: Feature | `attribute-filter` | Honua, GeoServer, QGIS | Complete | `results/20260328-204508/report.md` | Fresh 3-server rerun on the current deterministic harness |
| Common Standards: Feature | `spatial-bbox` | Honua, GeoServer, QGIS | Complete | `results/20260328-212511/report.md` | Fresh 3-server rerun on the current deterministic harness |
| Common Standards: Feature | `concurrent` | Honua, GeoServer, QGIS | Complete | `results/20260328-214959/report.md` | Fresh 3-server rerun on the current deterministic harness; QGIS had 1 failed request but remained below the test threshold |
| Common Standards: Raster | `wms-getmap` | Honua, GeoServer, QGIS | Complete | `results/20260329-090404/report.md` | Fresh 3-server rerun pinned to merged Honua trunk image `honua-geobench:trunk-20260329`; Honua leads on small, medium, and large |
| Common Standards: Raster | `wms-reprojection` | Honua, GeoServer, QGIS | Complete | `results/20260331-212245/report.md` | Fresh 3-server rerun on the current deterministic harness |
| Supplemental Native Protocols | `geoservices-query` | Honua, GeoServer GSR | Complete | `results/20260329-093029/report.md` | Fresh rerun pinned to merged Honua trunk image and GeoServer `2.28.x` + `gsr`; Honua wins small and large, GeoServer still leads on medium |
| Secondary Standards | `wfs-getfeature` | Honua, GeoServer | Complete | `results/20260329-094824/report.md` | Fresh rerun pinned to merged Honua trunk image `honua-geobench:trunk-20260329`; Honua may have omitted page totals, so its leads are diagnostic |
| Secondary Standards | `wfs-filtered` | Honua, GeoServer | Complete | `results/20260331-214615/report.md` | Honua-GeoServer filtered query rerun (equality, range, like) |
| Secondary Standards | `wms-filtered` | Honua, GeoServer | Pending | — | Added suite and harness support |
| Secondary Standards | `wmts` | Honua, GeoServer | Runnable | — | Both Honua (`/ogc/services/default/wmts`, `WebMercatorQuad`) and GeoServer (`gwc/service/wmts`) wired into `src/tests/wmts.js` |
| Secondary Standards | `wcs` | Honua, GeoServer | Runnable | — | Both Honua (`/ogc/services/default/wcs`) and GeoServer (`/geoserver/wcs`) wired into `src/tests/wcs.js` with GeoTIFF signature validation |
| Secondary Standards | `wms-getfeatureinfo` | Honua, GeoServer, QGIS | Runnable | — | Re-enabled against current Honua with a fixture check of every returned feature and oracle-validated `--protocol wms` campaign support |
| Modern Transfer & Raster | `mvt-tiles`, `geoservices-pbf`, `cog-export` | Honua, GeoServer where supported | Runnable | — | Added MVT (`/{z}/{x}/{y}.pbf`/`.mvt`), GeoServices PBF (`f=pbf`, `limit=1000`), and native COG/ImageServer `exportImage` suites |
| Production Workloads | `feature-corpus-v2`, `mixed-read-write`, `rbac-rls` | Honua, GeoServer where supported | Runnable | — | Complex polygons/polylines/multipolygons (`data/complex/generate.py`, 1M–5M+ rows), CRS reprojection (`4326 <-> 3857`), polygon intersects & distance predicates, concurrent read+write (`applyEdits` / OGC Part 4), RBAC/RLS + field masking, and Honua `OmitWhenExpensive` viewport mode |
| Supplemental Native Protocols | `geoservices-query` large seed sweep | Honua, GeoServer GSR | Complete | `results/20260329-104204-geoservices-query-sweep/report.md` | Three-salt large-bbox sweep on the pinned merged-trunk image; GeoServer retains the better median and p95, and the row is strongly seed-sensitive |
| Supplemental Native Protocols | `geoservices-export` | Honua | Complete | `results/20260331-222523/report.md` | Fresh Honua-only rerun on the current deterministic harness |
| Supplemental Native Protocols | `geoservices-identify` | Honua, GeoServer GSR | Pending | — | Added suite and harness support |

## Pending Canonical Reruns

| Family | Row | Target Servers | Status | Notes |
| --- | --- | --- | --- | --- |
| Common Standards: Feature | `attribute-filter` | Honua, GeoServer, QGIS | Pending | Rerun on the current cache-tier/reporting harness |
| Common Standards: Feature | `spatial-bbox` | Honua, GeoServer, QGIS | Pending | Rerun with viewport-bbox semantics and explicit bbox tolerance in report metadata |
| Common Standards: Feature | `concurrent` | Honua, GeoServer, QGIS | Pending | Rerun with workload-tagged concurrent p95/p99 reporting |
| Secondary Standards | `wms-filtered` | Honua, GeoServer | Pending | Harness implemented; awaiting canonical rerun on the updated warmup policy |
| Secondary Standards | `wmts` | GeoServer | Pending | Harness implemented as an explicit warm-tile-cache row; awaiting canonical rerun |
| Secondary Standards | `wcs` | GeoServer | Runnable | Self-contained benchmark coverage now uploads automatically; canonical 5-run validation still pending |
| Supplemental Native Protocols | `geoservices-identify` | Honua, GeoServer GSR | Pending | Harness implemented; awaiting canonical rerun |

## Not Part of the Canonical Matrix

| Row | Status | Notes |
| --- | --- | --- |
| `geoservices-query-diagnostics` | Diagnostic only | Useful for optimization work, not for the publishable matrix |
| `wms-getfeatureinfo` | Re-enabled for current Honua | Previously blocked in March (`results/20260331-220126/report.md`, HTTP 405); now re-enabled in both `src/tests/wms-getfeatureinfo.js` and oracle-validated `--protocol wms` campaigns |

## Discarded Runs

| Results Dir | Reason |
| --- | --- |
| `results/20260328-210952` | Partial `spatial-bbox` run aborted by a transient GeoServer startup miss before the 3-server row completed |

## 2026-04-02 update: GeoServer `wms-filtered` remains blocked

- Canonical rerun after fixing the `PropertyIsLike` `escape` attribute still failed on GeoServer under sustained load.
- Canonical artifact: `results/20260402-130945/report.md`
- Short repro artifact: `results/20260402-130553/report.md`
- Response-shape audit remained valid for `equality`, `range`, and `like`, so request construction is not the main blocker.
- During failure, the GeoServer JVM heap sat near full at roughly `1046560K / 1048576K`, and container logs reported `java.lang.OutOfMemoryError: Java heap space`.
- Matrix decision: keep `wms-filtered` blocked in the uncached baseline matrix under the current GeoServer 1 GiB heap profile.
- Any rerun with a larger or tuned GeoServer heap must be published as a separate tuned-memory track, not silently merged into the baseline matrix.
