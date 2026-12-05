CREATE EXTENSION IF NOT EXISTS postgis;
CREATE TABLE tile_points_dense (id bigint PRIMARY KEY, label text NOT NULL, geom geometry(Point,4326) NOT NULL);
INSERT INTO tile_points_dense
SELECT i + 1, md5(i::text)||md5((i+30000)::text)||md5((i+60000)::text)||md5((i+90000)::text),
       ST_Transform(ST_SetSRID(ST_Point(ST_XMin(tile)+(0.5+i%200)*span/200,
                                         ST_YMin(tile)+(0.5+i/200)*span/150),3857),4326)
FROM generate_series(0,29999) AS series(i)
CROSS JOIN (SELECT t AS tile, ST_XMax(t)-ST_XMin(t) AS span FROM ST_TileEnvelope(14,8192,8192) AS t) AS bounds;
CREATE TABLE tile_points_fit (LIKE tile_points_dense INCLUDING ALL);
INSERT INTO tile_points_fit SELECT * FROM tile_points_dense WHERE id <= 10000;
CREATE TABLE tile_lines (id bigint PRIMARY KEY, label text NOT NULL, geom geometry(LineString,4326) NOT NULL);
INSERT INTO tile_lines
SELECT row_no, md5(row_no::text),
       ST_Transform(ST_Translate(wiggle,0,-40-row_no*2),4326)
FROM generate_series(1,1000) AS rows(row_no)
CROSS JOIN (SELECT ST_MakeLine(ST_SetSRID(ST_Point(80+n*5, CASE WHEN n%2=0 THEN 1.85 ELSE -1.85 END),3857)
                               ORDER BY n) AS wiggle FROM generate_series(0,319) AS series(n)) AS template;
CREATE INDEX ON tile_points_dense USING gist(geom);
CREATE INDEX ON tile_points_fit USING gist(geom);
CREATE INDEX ON tile_lines USING gist(geom);
ANALYZE tile_points_dense;
ANALYZE tile_points_fit;
ANALYZE tile_lines;
