-- A single native 256x256 block. Unique band-1 values verify sample order.
WITH tile AS (
    SELECT ST_AddBand(ST_AddBand(
        ST_MakeEmptyRaster(256,256,0,16,0.0625,-0.0625,0,0,4326),
        '8BUI'::text,11::float8,0::float8),'8BUI'::text,22::float8,0::float8) AS rast
)
INSERT INTO honua.raster_data (layer_id,name,raster)
SELECT 1, 'mixed_http_block', ST_SetValue(ST_SetValue(ST_SetValue(ST_SetValue(
       rast,1,21,237,31),1,37,221,32),1,53,205,33),1,69,189,34) FROM tile;
ANALYZE honua.raster_data;
