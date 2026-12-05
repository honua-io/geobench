CREATE EXTENSION IF NOT EXISTS postgis;
CREATE TABLE public.edge_points (
    objectid bigint PRIMARY KEY,
    id text NOT NULL UNIQUE,
    amount numeric(35,10),
    observed_at timestamptz,
    note text,
    category text NOT NULL,
    secret_marker text NOT NULL,
    geom geometry(Point,4326) NOT NULL
);
INSERT INTO public.edge_points VALUES
    (1, '007-alpha', 12345678901234567890123.0123456789, '2023-07-01T10:30:00.123456+02:00', NULL, 'edge', 'private-A', ST_SetSRID(ST_Point(-157.85, 21.30),4326)),
    (2, 'σ-042', NULL, NULL, 'a "quote" & ü', 'edge', 'private-B', ST_SetSRID(ST_Point(-157.75, 21.25),4326)),
    (3, 'outside', -4.125, '2024-02-01T00:00:01Z', 'excluded', 'other', 'private-C', ST_SetSRID(ST_Point(10, 10),4326));
CREATE INDEX edge_points_geom ON public.edge_points USING gist(geom);
ANALYZE public.edge_points;
