-- Populate the source-mapped complex geometry and temporal layer on a fresh GeoBench database.
CREATE TABLE public.bench_polygons (
    id integer PRIMARY KEY,
    feature_name text NOT NULL,
    event_time timestamptz NOT NULL,
    geom geometry(Polygon,4326) NOT NULL
);
INSERT INTO public.bench_polygons
SELECT i, 'polygon-' || i, timestamptz '2020-01-01 00:00:00+00' + (i-1)*interval '1 day',
       ST_Buffer(ST_SetSRID(ST_MakePoint((i-1)%20,(i-1)/20),4326),0.35,128)
FROM generate_series(1,400) AS i;
CREATE INDEX ON public.bench_polygons USING gist (geom);
CREATE INDEX ON public.bench_polygons (event_time);
ANALYZE public.bench_polygons;
