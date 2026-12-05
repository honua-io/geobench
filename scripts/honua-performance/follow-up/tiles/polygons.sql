CREATE EXTENSION IF NOT EXISTS postgis;
CREATE TABLE tile_polygons(id bigint PRIMARY KEY, label text NOT NULL, geom geometry(Polygon,4326) NOT NULL);
-- Serrated north edge and flat south edge. Every fifth polygon straddles
-- the western boundary of the tile and extends past its 256-unit buffer.
INSERT INTO tile_polygons
SELECT row_no, md5(row_no::text),
       ST_Transform(ST_Translate(template.geom,CASE WHEN row_no%5=0 THEN -390 ELSE 0 END,-40-row_no*2),4326)
FROM generate_series(1,1000) AS rows(row_no)
CROSS JOIN (
    SELECT ST_MakePolygon(ST_MakeLine(ST_SetSRID(
        CASE WHEN n<320 THEN ST_Point(80+n*5,CASE WHEN n%2=0 THEN 1.85 ELSE -1.85 END)
             WHEN n=320 THEN ST_Point(1675,-12) WHEN n=321 THEN ST_Point(80,-12)
             ELSE ST_Point(80,1.85) END,3857) ORDER BY n)) AS geom
    FROM generate_series(0,322) AS series(n)
) AS template;
CREATE INDEX ON tile_polygons USING gist(geom);
ANALYZE tile_polygons;
DO $$ BEGIN
    IF (SELECT count(*) FROM tile_polygons WHERE ST_IsValid(geom)) <> 1000 THEN
        RAISE EXCEPTION 'invalid polygon fixture';
    END IF;
END $$;
