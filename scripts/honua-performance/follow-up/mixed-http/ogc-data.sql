-- Small copies for the native-ID and encoded GeoJSON paths; retain mapped controls.
CREATE TABLE public.bench_native_points (
    objectid integer PRIMARY KEY,
    feature_name text NOT NULL,
    geom geometry(Point,4326) NOT NULL
);
INSERT INTO public.bench_native_points
SELECT id, feature_name, geom FROM public.bench_points WHERE id <= 8 ORDER BY id;
CREATE TABLE public.bench_encoded_polygons (
    id integer PRIMARY KEY,
    feature_name text NOT NULL,
    geom geometry(Polygon,4326) NOT NULL
);
INSERT INTO public.bench_encoded_polygons
SELECT id, feature_name, geom FROM public.bench_polygons WHERE id <= 8 ORDER BY id;
ANALYZE public.bench_native_points;
ANALYZE public.bench_encoded_polygons;
