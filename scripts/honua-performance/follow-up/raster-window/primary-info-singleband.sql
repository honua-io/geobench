SELECT id, layer_id, name, width, height, band_count, pixel_type, srid,
       ST_BandNoDataValue(raster, 1) AS nodata_value,
       CASE WHEN ST_NumBands(raster) = 1 THEN TRUE ELSE
            (SELECT bool_and(ST_BandNoDataValue(raster, band) IS NOT DISTINCT FROM ST_BandNoDataValue(raster, 1))
             FROM generate_series(1, ST_NumBands(raster)) band)
       END AS uniform_nodata,
       ST_UpperLeftX(raster) AS upper_left_x,
       ST_ScaleX(raster) AS scale_x,
       ST_SkewX(raster) AS skew_x,
       ST_UpperLeftY(raster) AS upper_left_y,
       ST_SkewY(raster) AS skew_y,
       ST_ScaleY(raster) AS scale_y,
       ST_XMin(ST_Envelope(raster)) AS xmin,
       ST_YMin(ST_Envelope(raster)) AS ymin,
       ST_XMax(ST_Envelope(raster)) AS xmax,
       ST_YMax(ST_Envelope(raster)) AS ymax,
       acquisition_date,
       created_at, updated_at
FROM "honua".raster_data
WHERE layer_id = $1
ORDER BY COALESCE(acquisition_date, created_at) DESC, created_at DESC, id DESC
LIMIT 1
