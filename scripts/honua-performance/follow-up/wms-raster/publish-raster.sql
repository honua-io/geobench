-- Run once after the vector trials in the disposable GeoBench WMS database.
-- WMS dispatches on resource type. The source raster already uses storage layer 1.
-- Retain the old snapshot and replace only the active metadata revision.
DO $fixture$
DECLARE
    active honua.metadata_v2_current%ROWTYPE;
    snapshot honua.metadata_v2_snapshots%ROWTYPE;
    graph jsonb;
    resource jsonb;
    binding jsonb;
    next_revision bigint;
    next_etag text;
    fixture_idx text;
    stamp timestamptz := clock_timestamp();
BEGIN
    IF current_database() <> 'geobench' OR current_user <> 'geobench'
       OR (SELECT count(*) FROM honua.raster_data) <> 1
       OR NOT EXISTS (
           SELECT 1 FROM honua.raster_data
           WHERE id = 1 AND layer_id = 1 AND name = 'bench_raster'
             AND description = 'GeoBench source SHA-256 24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b'
             AND srid = 4326 AND width = 7200 AND height = 3600 AND band_count = 1 AND pixel_type = '16BUI'
       ) OR (SELECT count(*) FROM honua.raster_blocks WHERE overview_factor = 1) <> 435
       OR EXISTS (SELECT 1 FROM honua.raster_tiles) THEN
        RAISE EXCEPTION 'Expected disposable GeoBench source-only raster fixture';
    END IF;

    SELECT * INTO STRICT active FROM honua.metadata_v2_current WHERE environment = 'Production' FOR UPDATE;
    SELECT * INTO STRICT snapshot FROM honua.metadata_v2_snapshots
        WHERE environment = active.environment AND revision = active.revision;
    graph := snapshot.document;
    resource := graph #> '{resources,0}';
    binding := graph #> '{storageBindings,0}';
    IF (graph->'resources' = graph->'objects' AND graph->'layers' = graph->'publications'
        AND jsonb_array_length(graph->'storageBindings') = 1
        AND binding @> '{"storageLayerId":1,"locator":"public.bench_points"}'
        AND binding->>'resourceId' = resource #>> '{metadata,id}'
        AND binding #>> '{metadata,id}' = resource->>'primaryStorageBindingId'
        AND resource @> '{"type":"feature-dataset","objectType":"feature-dataset","metadata":{"name":"bench_points"}}'
        AND graph->'services' @> '[{"metadata":{"id":"svc-publish-default","name":"default"},"protocols":["Wms"]}]'
        AND jsonb_array_length(graph->'publications') = 2
        AND (SELECT bool_and(p->>'serviceId' = 'svc-publish-default'
                          AND p->>'resourceId' = binding->>'resourceId'
                          AND p->>'storageBindingId' = binding #>> '{metadata,id}')
             FROM jsonb_array_elements(graph->'publications') p)) IS NOT TRUE THEN
        RAISE EXCEPTION 'Expected the original GeoBench vector graph with storage layer 1';
    END IF;

    resource := resource || jsonb_build_object(
        'metadata', (resource->'metadata') || jsonb_build_object(
            'name', 'bench_raster', 'title', 'bench_raster', 'description', 'GeoBench source raster', 'updatedAt', stamp),
        'type', 'raster-dataset', 'objectType', 'raster-dataset',
        'display', NULL, 'style', NULL, 'schemaFields', '[]'::jsonb,
        'styleResourceIds', '[]'::jsonb, 'styleObjectIds', '[]'::jsonb,
        'spatial', '{"spatialReference":{"srid":4326,"crs":"EPSG:4326","isGeographic":true},
                     "bbox":{"west":-180,"south":-90,"east":180,"north":90}}'::jsonb);
    graph := jsonb_set(graph, '{resources,0}', resource);
    graph := jsonb_set(graph, '{objects}', graph->'resources');
    graph := jsonb_set(graph, '{publications,0,metadata,title}', '"bench_raster"');
    graph := jsonb_set(graph, '{publications,1,metadata,title}', '"bench_raster"');
    graph := jsonb_set(graph, '{layers}', graph->'publications');

    SELECT max(revision) + 1 INTO next_revision FROM honua.metadata_v2_snapshots WHERE environment = active.environment;
    graph := graph || jsonb_build_object('revision', next_revision, 'generatedAt', stamp);
    next_etag := '"' || encode(sha256(convert_to(graph::text, 'UTF8')), 'hex') || '"';
    INSERT INTO honua.metadata_v2_snapshots(environment, revision, schema_version, api_version, document, etag, generated_at, created_at)
        VALUES (active.environment, next_revision, snapshot.schema_version, snapshot.api_version, graph, next_etag, stamp, stamp);
    FOREACH fixture_idx IN ARRAY ARRAY['metadata_v2_connections_idx','metadata_v2_resources_idx','metadata_v2_storage_bindings_idx',
                                      'metadata_v2_services_idx','metadata_v2_publications_idx'] LOOP
        EXECUTE format('INSERT INTO honua.%1$I SELECT (jsonb_populate_record(NULL::honua.%1$I,
                        to_jsonb(idx)||jsonb_build_object(''revision'', $3))).*
                        FROM honua.%1$I idx WHERE environment=$1 AND revision=$2',fixture_idx)
            USING active.environment, active.revision, next_revision;
    END LOOP;
    UPDATE honua.metadata_v2_resources_idx SET name = 'bench_raster', type = 'RasterDataset'
        WHERE environment = active.environment AND revision = next_revision
          AND resource_id = binding->>'resourceId' AND primary_storage_binding_id = binding #>> '{metadata,id}'
          AND name = 'bench_points' AND type = 'FeatureDataset';
    IF NOT FOUND THEN RAISE EXCEPTION 'Unexpected GeoBench resource index'; END IF;
    UPDATE honua.metadata_v2_current SET revision = next_revision, etag = next_etag, activated_at = stamp
        WHERE environment = active.environment;
    RAISE NOTICE 'Activated default:bench_raster on storage 1, revision % (was %)', next_revision, active.revision;
END $fixture$;
