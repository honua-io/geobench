# HTTP path eligibility

The replay schedules fourteen cases per cycle. Ten reach at least one of the nine changed implementations across Honua revisions `9d6b788bdbe1` and `99531f8e44a`. The four controls remain in the overall latency and throughput results. The tenth eligible case exercises a conditional response on the same native-item path. The exact-time WMS oracle runs separately during verification.

Run `trace-paths.py` before timing to record one serial request per case per arm. Each receipt stores the HTTP status, content type, byte count and ordered feature or raster SQL with bound values omitted. Counts below exclude unrelated catalog, auth and health SQL. The driver also checks wire response contents. SQL establishes the database branch. The serializer statements below use the pinned source and fixture shape to identify in-process branches, without per-method profiling.

| Request | Baseline → candidate | Eligibility and limits |
| --- | --- | --- |
| OGC numeric item and matching conditional item | 2 → 1 reads of the same row per request, HTTP 200 and 304 respectively | The mapped source table exposes the canonical `objectid` key. The candidate reuses the storage snapshot from public-ID resolution in `OgcFeaturesQueryHandler`. |
| OGC encoded polygon page | 1 → 1 ordered queries selecting `ST_AsGeoJSON(ST_ForcePolygonCCW(geometry), 8, 0)` from managed `features` | Eight rings contain 513 positions each. Selecting `properties=feature_name` uses the buffered encoded path. The default precision and absence of geometry simplification route polygon coordinates through `TryConvertGeoJsonWithoutNts`, `RewriteCoordinatesJson` and the changed position writer. This case depends on the inherited binding documented below. |
| FeatureServer attributes | 1 → 1 mapped projections, `ST_AsBinary` → `NULL::bytea AS geometry` | The request sets `returnGeometry=false`. |
| FeatureServer point PBF | 1 → 1 WKB projections from mapped points | The page materializes 128 XY points below the default streaming threshold of 1,000. The candidate's `PbfQueryFormatter` uses the fixed-size single-point WKB reader in the materialized writer. The oracle checks the projected field, feature attributes and two encoded ordinates per point. Streaming protobuf framing has separate eligibility. |
| ImageServer getSamples | 12 → 1 raster statements | Four ordered samples in the raster's native CRS previously made independent metadata, SRID and pixel reads. The candidate batches the points in the native raster CTE. The oracle checks both bands for each point. |
| ImageServer identify | 3 → 3 raster statements | The rendered query changes from carrying `rd.raster AS src` to the materialized rendered CTE carrying `rd.band_count AS source_band_count`. The request samples a covered pixel. |
| FeatureServer estimated count and extent | 2 → 1 mapped aggregates | The candidate combines exact count and extent on the 400-row polygon source. |
| WMS nearest time | 6 → 4 source statements | The explicit nonexact time is between two daily timestamps. The candidate issues two ordered time-only projections before rendering. The layer has only a start time, so this measures the before and after probes. The separate exact-time reference verifies rendered pixels. |
| WFS attribute-only GML | 3 → 3 mapped statements, page geometry changes from WKB to `NULL::bytea` | The mapped store uses the generic GML writer. Both arms also issue two exact counts. The request projects one public property and omits geometry. Native SQL GML serialization follows a separate store interface. |
| GML item control | 3 → 3 mapped statements | A distinct layer uses `id` as the source primary key. The GML route reads row WKB twice and performs a count on both arms. |
| FeatureServer geometry control | 1 → 1 WKB projections | The request explicitly asks for geometry. |
| WMS default-time control | 2 → 2 source statements | The default map fetches temporal metadata and render geometry. |
| WFS geometry control | 3 → 3 mapped statements | Each arm runs the two counts and returns WKB for the page. |

## Reaching the encoded managed reader

A normal saved-connection publication writes an explicit storage-binding override to the publication, including for managed imports. On both pins, the OGC handler resolves an explicit override to a mapped feature reader. The default managed feature store supplies the encoded GeoJSON interface when the publication inherits its resource's primary storage binding. This is a supported catalog topology. See `MetadataV2GraphValidation.Validate`, `MetadataV2GraphSnapshotExtensions` and `OgcFeaturesQueryHandler.ResolveReaderAsync` in the pinned source.

Setup first imports eight polygons through the public admin API in managed mode. In the private disposable database, `ogc-encoded-graph.sql` seeds a new graph revision with that single publication inheriting its resource's primary managed binding. The other publications and their explicit bindings are copied as published. After the servers load that revision, the ordinary public `GET /ogc/features/collections/4/items?f=json&limit=8&properties=feature_name` reaches the encoded path. The receipt confirms the query uses managed `features`. This targeted topology establishes feasibility. The campaign assigns its share explicitly and does not estimate prevalence among deployments.

The native item, FeatureServer attributes, PBF, estimates, WMS and WFS cases use ordinary source-backed publications. The raster cases query the private two-band raster fixture. Because the two pins differ in all nine implementations together, each measured difference is the net change for its request shape.
