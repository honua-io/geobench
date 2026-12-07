-- Read-only receipt for the dedicated native raster fixture.
SELECT jsonb_pretty(jsonb_build_object(
    'postgres', version(),
    'postgis', PostGIS_Full_Version(),
    'allowlist', current_setting('postgis.gdal_enabled_drivers', true),
    'drivers', (SELECT jsonb_agg(short_name ORDER BY short_name) FROM ST_GDALDrivers()
                WHERE can_read AND can_write AND short_name IN ('GTiff', 'PNG', 'JPEG')),
    'rasters', (SELECT jsonb_agg(jsonb_build_object(
        'id', id, 'layer', layer_id, 'name', name, 'description', description,
        'srid', ST_SRID(raster), 'width', ST_Width(raster), 'height', ST_Height(raster),
        'bands', ST_NumBands(raster), 'band1_type', ST_BandPixelType(raster, 1),
        'band1_nodata', ST_BandNoDataValue(raster, 1), 'stored_raster_bytes', pg_column_size(raster))) FROM honua.raster_data),
    'source_table_toast_heap_bytes', (SELECT pg_relation_size(reltoastrelid) FROM pg_class
                                     WHERE oid = 'honua.raster_data'::regclass),
    'blocks_by_factor', (SELECT jsonb_object_agg(overview_factor, ct)
                         FROM (SELECT overview_factor, count(*) ct FROM honua.raster_blocks GROUP BY 1) AS levels),
    'presentation_tiles_by_zoom', (SELECT COALESCE(jsonb_object_agg(zoom_level, ct), '{}'::jsonb)
                         FROM (SELECT zoom_level, count(*) ct FROM honua.raster_tiles GROUP BY 1) AS tiled),
    'block_indexes', (SELECT jsonb_agg(indexdef ORDER BY indexname) FROM pg_indexes
                      WHERE schemaname='honua' AND tablename='raster_blocks'),
    'database_settings', (SELECT jsonb_object_agg(name, setting) FROM pg_settings WHERE name IN
                          ('jit', 'plan_cache_mode', 'shared_buffers', 'work_mem', 'max_parallel_workers_per_gather',
                           'track_io_timing', 'log_min_duration_statement', 'track_activity_query_size', 'pg_stat_statements.track_planning'))
));
