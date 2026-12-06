SELECT json_build_object(
    'point_count', (SELECT count(*) FROM public.bench_points),
    'polygon_count', p.polygon_count,
    'min_polygon_vertices', p.min_vertices,
    'max_polygon_vertices', p.max_vertices,
    'unique_temporal_dates', p.unique_dates,
    'native_point_count', (SELECT count(*) FROM public.bench_native_points),
    'encoded_count', m.encoded_count,
    'encoded_first_id', m.first_id,
    'encoded_last_id', m.last_id,
    'encoded_min_vertices', m.min_vertices,
    'encoded_max_vertices', m.max_vertices,
    'encoded_primary_binding', r.primary_storage_binding_id,
    'encoded_uses_inherited_binding', g.storage_binding_id IS NULL,
    'raster_block', (SELECT json_build_array(ST_Width(raster), ST_Height(raster), ST_NumBands(raster))
        FROM honua.raster_data WHERE name = 'mixed_http_block'),
    'vector_bindings', (SELECT json_object_agg(layer_name, json_build_object(
        'schema', table_schema, 'table', table_name, 'source_backed', (storage_options->>'sourceBacked')::boolean))
        FROM honua.layers WHERE layer_name IN ('bench_points', 'bench_polygons', 'bench_native_points', 'bench_encoded_polygons'))
)
FROM (
    SELECT count(*) AS polygon_count, min(ST_NPoints(geom)) AS min_vertices,
        max(ST_NPoints(geom)) AS max_vertices, count(DISTINCT event_time) AS unique_dates
    FROM public.bench_polygons
) p
CROSS JOIN (
    SELECT count(*) AS encoded_count, min(objectid) AS first_id, max(objectid) AS last_id,
        min(ST_NPoints(geometry)) AS min_vertices, max(ST_NPoints(geometry)) AS max_vertices
    FROM public.features WHERE layer_id = 4
) m
CROSS JOIN honua.metadata_v2_current c
JOIN honua.metadata_v2_resources_idx r ON r.environment = c.environment AND r.revision = c.revision
JOIN honua.metadata_v2_publications_idx g ON g.environment = c.environment AND g.revision = c.revision
WHERE c.environment = 'Production' AND r.resource_id = 'res-layer-4' AND g.publication_id = 'pub-svc-publish-default-layer-4';
