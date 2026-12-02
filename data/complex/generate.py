#!/usr/bin/env python3
"""Generate deterministic complex-geometry PostGIS datasets (polygons, polylines, multipolygons).

Produces 1M-5M+ rows across parcels, roads, and administrative boundaries to exceed
PostgreSQL shared_buffers and exercise WKB decoding, simplification, ring-winding
normalization, and disk I/O.

Usage:
  python3 data/complex/generate.py --preset medium
  python3 data/complex/generate.py --preset large --output data/complex/init.sql
  python3 data/complex/generate.py --preset smoke --output /tmp/complex-smoke.sql
"""

import argparse
import math
import os
import random
import sys
from datetime import datetime, timedelta, timezone

SEED = 42

PRESETS = {
    "smoke": {"parcels": 600, "roads": 300, "boundaries": 100},
    "medium": {"parcels": 600_000, "roads": 350_000, "boundaries": 50_000},
    "large": {"parcels": 3_000_000, "roads": 1_800_000, "boundaries": 200_000},
}

CATEGORIES = [
    "residential", "commercial", "industrial", "agricultural", "park",
    "civic", "utility", "transit", "waterfront", "mixed_use",
]
ROAD_CLASSES = ["motorway", "trunk", "primary", "secondary", "tertiary", "residential"]
ADMIN_LEVELS = ["state", "county", "municipality", "district", "ward"]
STATUSES = ["active", "inactive", "pending", "archived", "draft"]
COUNTRY_CODES = [
    "US", "US", "US", "US",
    "BR", "BR",
    "FR", "DE", "GB", "ES",
    "JP", "JP", "CN", "KR",
    "AU", "AU",
    "IN", "NG", "ZA", "MX",
]

HOTSPOTS = [
    (-73.98, 40.75, 1.5),   # NYC
    (2.35, 48.86, 1.5),     # Paris
    (139.69, 35.69, 1.5),   # Tokyo
    (-46.63, -23.55, 1.5),  # Sao Paulo
    (151.21, -33.87, 1.5),  # Sydney
]


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


def random_center(rng):
    if rng.random() < 0.7:
        lon_c, lat_c, spread = rng.choice(HOTSPOTS)
        lon = lon_c + rng.gauss(0, spread)
        lat = lat_c + rng.gauss(0, spread)
    else:
        lon = rng.uniform(-175.0, 175.0)
        lat = rng.uniform(-55.0, 65.0)
    return clamp(lon, -178.0, 178.0), clamp(lat, -80.0, 80.0)


def random_timestamp(rng, start_year=2020, end_year=2025):
    start = datetime(start_year, 1, 1, tzinfo=timezone.utc)
    end = datetime(end_year, 12, 31, tzinfo=timezone.utc)
    ts = start + timedelta(seconds=rng.uniform(0, (end - start).total_seconds()))
    return ts.strftime("%Y-%m-%d %H:%M:%S+00")


def star_ring(cx, cy, base_radius, vertex_count, phase, wobble_amp, clockwise=False):
    """Build a valid, simple, non-self-intersecting closed linear ring with N vertices."""
    step = (2.0 * math.pi) / vertex_count
    coords = []
    for k in range(vertex_count):
        angle = (-k * step) if clockwise else (k * step)
        # Bounded harmonic modulation guarantees strictly positive radius -> simple polygon.
        r = base_radius * (1.0 + wobble_amp * (0.6 * math.sin(3.0 * angle + phase) + 0.4 * math.cos(7.0 * angle - phase)))
        x = clamp(cx + r * math.cos(angle), -180.0, 180.0)
        y = clamp(cy + r * math.sin(angle), -85.0, 85.0)
        coords.append(f"{x:.6f} {y:.6f}")
    coords.append(coords[0])
    return "(" + ",".join(coords) + ")"


def build_parcel_wkt(rng, vertex_count=256, include_hole=False):
    cx, cy = random_center(rng)
    radius = rng.uniform(0.002, 0.025)
    phase = rng.uniform(0.0, 2.0 * math.pi)
    # Alternate exterior winding so GeoJSON RFC 7946 ring-winding normalization is exercised.
    clockwise = (rng.random() < 0.5)
    outer = star_ring(cx, cy, radius, vertex_count, phase, 0.22, clockwise=clockwise)
    if include_hole:
        hole_vertices = max(16, vertex_count // 4)
        inner = star_ring(cx, cy, radius * 0.35, hole_vertices, phase + 1.0, 0.12, clockwise=not clockwise)
        return f"SRID=4326;POLYGON({outer},{inner})"
    return f"SRID=4326;POLYGON({outer})"


def build_road_wkt(rng, vertex_count=200):
    cx, cy = random_center(rng)
    heading = rng.uniform(0.0, 2.0 * math.pi)
    segment_len = rng.uniform(0.0005, 0.003)
    x, y = cx, cy
    pts = [f"{x:.6f} {y:.6f}"]
    for step_idx in range(1, vertex_count):
        heading += rng.gauss(0.0, 0.08) + 0.03 * math.sin(step_idx * 0.2)
        x = clamp(x + segment_len * math.cos(heading), -180.0, 180.0)
        y = clamp(y + segment_len * math.sin(heading), -85.0, 85.0)
        pts.append(f"{x:.6f} {y:.6f}")
    return f"SRID=4326;LINESTRING({','.join(pts)})"


def build_boundary_wkt(rng, vertex_count=200, parts=2):
    cx, cy = random_center(rng)
    base_radius = rng.uniform(0.03, 0.15)
    polys = []
    for p in range(parts):
        offset_x = cx + p * base_radius * 2.8
        offset_y = cy + (p % 2) * base_radius * 0.5
        phase = rng.uniform(0.0, 2.0 * math.pi)
        ring = star_ring(offset_x, offset_y, base_radius, vertex_count, phase, 0.25, clockwise=(p % 2 == 1))
        polys.append(f"({ring})")
    return f"SRID=4326;MULTIPOLYGON({','.join(polys)})"


def generate(output_path, parcels, roads, boundaries, parcel_vertices=256, road_vertices=200, boundary_vertices=200):
    if min(parcels, roads, boundaries) < 0:
        raise ValueError("Row counts must be non-negative")
    if min(parcel_vertices, road_vertices, boundary_vertices) < 4:
        raise ValueError("Vertex counts must be at least 4")
    rng = random.Random(SEED)
    total = parcels + roads + boundaries
    parent = os.path.dirname(os.path.abspath(output_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("-- GeoBench: Complex geometry dataset (deterministic, seed=42)\n")
        f.write(
            f"-- Parcels: {parcels:,} ({parcel_vertices}v polygons), "
            f"Roads: {roads:,} ({road_vertices}v polylines), "
            f"Boundaries: {boundaries:,} ({boundary_vertices * 2}v multipolygons), "
            f"Total: {total:,}\n\n"
        )
        f.write("CREATE EXTENSION IF NOT EXISTS postgis;\n\n")

        # 1. Parcels (Polygon)
        f.write("DROP TABLE IF EXISTS bench_parcels CASCADE;\n")
        f.write(
            """CREATE TABLE bench_parcels (
    id              SERIAL PRIMARY KEY,
    feature_name    VARCHAR(100) NOT NULL,
    category        VARCHAR(32) NOT NULL,
    status          VARCHAR(20) NOT NULL,
    priority        INTEGER NOT NULL,
    area_sqm        DOUBLE PRECISION NOT NULL,
    assessed_value  INTEGER NOT NULL,
    created_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    country_code    CHAR(2) NOT NULL,
    description     TEXT NOT NULL,
    geom            GEOMETRY(Polygon, 4326) NOT NULL
);\n\n"""
        )
        if parcels > 0:
            f.write(
                "COPY bench_parcels "
                "(feature_name, category, status, priority, area_sqm, assessed_value, "
                "created_at, updated_at, country_code, description, geom) FROM stdin;\n"
            )
            for i in range(1, parcels + 1):
                created = random_timestamp(rng)
                created_dt = datetime.strptime(created, "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=timezone.utc)
                updated = (created_dt + timedelta(days=rng.uniform(0, 365))).strftime("%Y-%m-%d %H:%M:%S+00")
                geom = build_parcel_wkt(rng, vertex_count=parcel_vertices, include_hole=(i % 5 == 0))
                f.write(
                    "\t".join([
                        f"parcel_{i}",
                        rng.choice(CATEGORIES),
                        rng.choice(STATUSES),
                        str(rng.randint(1, 5)),
                        f"{rng.uniform(250.0, 250000.0):.2f}",
                        str(rng.randint(50_000, 5_000_000)),
                        created,
                        updated,
                        rng.choice(COUNTRY_CODES),
                        f"Deterministic benchmark parcel {i} with {parcel_vertices} ring vertices",
                        geom,
                    ]) + "\n"
                )
            f.write("\\.\n\n")

        f.write("CREATE INDEX idx_bench_parcels_geom ON bench_parcels USING gist (geom);\n")
        f.write("CREATE INDEX idx_bench_parcels_category ON bench_parcels USING btree (category);\n")
        f.write("CREATE INDEX idx_bench_parcels_country ON bench_parcels USING btree (country_code);\n")
        f.write("CREATE INDEX idx_bench_parcels_name ON bench_parcels USING btree (feature_name varchar_pattern_ops);\n")
        f.write("ANALYZE bench_parcels;\n\n")

        # 2. Roads (LineString)
        f.write("DROP TABLE IF EXISTS bench_roads CASCADE;\n")
        f.write(
            """CREATE TABLE bench_roads (
    id              SERIAL PRIMARY KEY,
    feature_name    VARCHAR(100) NOT NULL,
    category        VARCHAR(32) NOT NULL,
    status          VARCHAR(20) NOT NULL,
    priority        INTEGER NOT NULL,
    length_m        DOUBLE PRECISION NOT NULL,
    speed_limit_kph INTEGER NOT NULL,
    created_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    country_code    CHAR(2) NOT NULL,
    description     TEXT NOT NULL,
    geom            GEOMETRY(LineString, 4326) NOT NULL
);\n\n"""
        )
        if roads > 0:
            f.write(
                "COPY bench_roads "
                "(feature_name, category, status, priority, length_m, speed_limit_kph, "
                "created_at, updated_at, country_code, description, geom) FROM stdin;\n"
            )
            for i in range(1, roads + 1):
                created = random_timestamp(rng)
                created_dt = datetime.strptime(created, "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=timezone.utc)
                updated = (created_dt + timedelta(days=rng.uniform(0, 365))).strftime("%Y-%m-%d %H:%M:%S+00")
                geom = build_road_wkt(rng, vertex_count=road_vertices)
                f.write(
                    "\t".join([
                        f"road_{i}",
                        rng.choice(ROAD_CLASSES),
                        rng.choice(STATUSES),
                        str(rng.randint(1, 5)),
                        f"{rng.uniform(100.0, 45000.0):.2f}",
                        str(rng.choice([30, 50, 60, 80, 100, 120])),
                        created,
                        updated,
                        rng.choice(COUNTRY_CODES),
                        f"Deterministic benchmark road segment {i} with {road_vertices} vertices",
                        geom,
                    ]) + "\n"
                )
            f.write("\\.\n\n")

        f.write("CREATE INDEX idx_bench_roads_geom ON bench_roads USING gist (geom);\n")
        f.write("CREATE INDEX idx_bench_roads_category ON bench_roads USING btree (category);\n")
        f.write("CREATE INDEX idx_bench_roads_country ON bench_roads USING btree (country_code);\n")
        f.write("ANALYZE bench_roads;\n\n")

        # 3. Admin Boundaries (MultiPolygon)
        f.write("DROP TABLE IF EXISTS bench_admin_boundaries CASCADE;\n")
        f.write(
            """CREATE TABLE bench_admin_boundaries (
    id              SERIAL PRIMARY KEY,
    feature_name    VARCHAR(100) NOT NULL,
    category        VARCHAR(32) NOT NULL,
    status          VARCHAR(20) NOT NULL,
    priority        INTEGER NOT NULL,
    area_sqkm       DOUBLE PRECISION NOT NULL,
    population      INTEGER NOT NULL,
    created_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at      TIMESTAMP WITH TIME ZONE NOT NULL,
    country_code    CHAR(2) NOT NULL,
    description     TEXT NOT NULL,
    geom            GEOMETRY(MultiPolygon, 4326) NOT NULL
);\n\n"""
        )
        if boundaries > 0:
            f.write(
                "COPY bench_admin_boundaries "
                "(feature_name, category, status, priority, area_sqkm, population, "
                "created_at, updated_at, country_code, description, geom) FROM stdin;\n"
            )
            for i in range(1, boundaries + 1):
                created = random_timestamp(rng)
                created_dt = datetime.strptime(created, "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=timezone.utc)
                updated = (created_dt + timedelta(days=rng.uniform(0, 365))).strftime("%Y-%m-%d %H:%M:%S+00")
                geom = build_boundary_wkt(rng, vertex_count=boundary_vertices, parts=2)
                f.write(
                    "\t".join([
                        f"boundary_{i}",
                        rng.choice(ADMIN_LEVELS),
                        rng.choice(STATUSES),
                        str(rng.randint(1, 5)),
                        f"{rng.uniform(5.0, 25000.0):.2f}",
                        str(rng.randint(1_000, 10_000_000)),
                        created,
                        updated,
                        rng.choice(COUNTRY_CODES),
                        f"Deterministic benchmark admin boundary {i} with {boundary_vertices * 2} vertices",
                        geom,
                    ]) + "\n"
                )
            f.write("\\.\n\n")

        f.write("CREATE INDEX idx_bench_admin_boundaries_geom ON bench_admin_boundaries USING gist (geom);\n")
        f.write("CREATE INDEX idx_bench_admin_boundaries_category ON bench_admin_boundaries USING btree (category);\n")
        f.write("CREATE INDEX idx_bench_admin_boundaries_country ON bench_admin_boundaries USING btree (country_code);\n")
        f.write("ANALYZE bench_admin_boundaries;\n")

    size_mb = os.path.getsize(output_path) / (1024 * 1024)
    print(
        f"Generated {total:,} complex features "
        f"({parcels:,} parcels, {roads:,} roads, {boundaries:,} boundaries) "
        f"-> {output_path} ({size_mb:.1f} MB)",
        file=sys.stderr,
    )
    return {"parcels": parcels, "roads": roads, "boundaries": boundaries, "total": total}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Generate GeoBench complex-geometry PostGIS dataset")
    parser.add_argument(
        "--preset",
        choices=sorted(PRESETS),
        default="medium",
        help="Dataset size preset: smoke (1K), medium (1M), large (5M)",
    )
    parser.add_argument("--parcels", type=int, help="Override parcel polygon count")
    parser.add_argument("--roads", type=int, help="Override road linestring count")
    parser.add_argument("--boundaries", type=int, help="Override admin boundary multipolygon count")
    parser.add_argument("--parcel-vertices", type=int, default=256, help="Vertices per parcel exterior ring")
    parser.add_argument("--road-vertices", type=int, default=200, help="Vertices per road linestring")
    parser.add_argument("--boundary-vertices", type=int, default=200, help="Vertices per boundary polygon part")
    parser.add_argument(
        "--output",
        default=os.path.join(os.path.dirname(__file__), "init.sql"),
        help="Output SQL path (default: data/complex/init.sql)",
    )
    args = parser.parse_args(argv)
    counts = dict(PRESETS[args.preset])
    if args.parcels is not None:
        counts["parcels"] = args.parcels
    if args.roads is not None:
        counts["roads"] = args.roads
    if args.boundaries is not None:
        counts["boundaries"] = args.boundaries
    generate(
        args.output,
        counts["parcels"],
        counts["roads"],
        counts["boundaries"],
        parcel_vertices=args.parcel_vertices,
        road_vertices=args.road_vertices,
        boundary_vertices=args.boundary_vertices,
    )


if __name__ == "__main__":
    main()
