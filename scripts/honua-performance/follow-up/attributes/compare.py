"""Compare PostgreSQL binary payloads for GeoServices, WFS and WMS attribute-only reads."""

import argparse
import json
import struct
import subprocess
import time


def query(container, sql):
    return subprocess.check_output([
        "docker", "exec", container, "psql", "-U", "postgres", "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", sql,
    ])


def page(container, select_sql):
    payload = query(container, f"COPY ({select_sql}) TO STDOUT (FORMAT BINARY)")
    if payload[:19] != b"PGCOPY\n\xff\r\n\0" + bytes(8):
        raise ValueError("Unexpected binary COPY header")
    offset = 19
    rows = []
    while (field_count := struct.unpack_from(">h", payload, offset)[0]) != -1:
        if field_count not in (3, 4):
            raise ValueError(f"Unexpected field count {field_count}")
        offset += 2
        fields = []
        for _ in range(field_count):
            size = struct.unpack_from(">i", payload, offset)[0]
            offset += 4
            fields.append(None if size == -1 else payload[offset:offset + size])
            offset += max(size, 0)
        rows.append(fields)
    if payload[offset:] != b"\xff\xff":
        raise ValueError("Unexpected binary COPY trailer")
    return len(payload), rows


def compare_projection(container, columns, selection, expected_count, geometry_pair=("ST_AsBinary(geom)", "NULL::bytea")):
    def select(geometry):
        return f"SELECT objectid, {geometry} AS geometry, {columns} FROM polygons {selection}"

    old_size, baseline = page(container, select(geometry_pair[0]))
    new_size, candidate = page(container, select(geometry_pair[1]))
    if len(baseline) != expected_count or len(candidate) != expected_count or any(
        a[0] != b[0] or a[2:] != b[2:] or not a[1] or b[1] is not None
        for a, b in zip(baseline, candidate, strict=True)
    ):
        raise ValueError("Attribute, ID, geometry projection, total count or result count mismatch")
    return {"features": len(baseline), "baseline_bytes": old_size, "candidate_bytes": new_size}, baseline


def temporal_value(field):
    # The DateTime filter and the typed ORDER BY both accept ISO strings and epoch milliseconds.
    value = f"NULLIF(attrs ->> '{field}', '')"
    return (f"(CASE WHEN {value} ~ '^-?[0-9]+$' THEN to_timestamp({value}::double precision / 1000.0) "
            f"ELSE {value}::timestamptz END)")


def plan_rows(container, sql):
    plan = json.loads(query(container, f"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) {sql}"))[0]["Plan"]

    def nodes(node):
        yield {"type": node["Node Type"], "rows": node["Actual Rows"], "loops": node["Actual Loops"],
               "removed_by_filter": node.get("Rows Removed by Filter", 0)}
        for child in node.get("Plans", []):
            yield from nodes(child)

    return list(nodes(plan))


def compare_wms(container, vertices):
    query(container, """
        UPDATE polygons SET attrs = attrs || jsonb_build_object(
            'observed_at', CASE WHEN objectid % 2 = 0 THEN to_jsonb(1735689600000 + objectid * 3600000)
                                ELSE to_jsonb(to_char(timestamp '2025-01-01' + objectid * interval '1 hour',
                                                      'YYYY-MM-DD"T"HH24:MI:SS"Z"')) END,
            'valid_until', CASE WHEN objectid % 8 <> 0 THEN 1735689600000 + objectid * 3600000 + 1800000 END);
        ANALYZE polygons;
    """)
    start = temporal_value("observed_at")
    end = temporal_value("valid_until")
    # Single-field OutFields preserves absent JSON keys, returns text, and uses the store's paged window count.
    projected = """(CASE WHEN attrs ? 'observed_at' THEN jsonb_build_object('observed_at', attrs -> 'observed_at')
                  ELSE '{}'::jsonb END)::text AS attrs"""
    columns = f"{projected}, COUNT(*) OVER() AS total_count"
    nearest = "timestamptz '2025-01-07 06:45+00'"
    overlap = "timestamptz '2025-01-07 07:15+00'"
    cases = [
        ("wms_nearest_time_before", f"{start} <= {nearest} ORDER BY {start} DESC, objectid ASC",
         150, 1736229600000, 150),
        ("wms_temporal_overlap", f"COALESCE({end}, {start}) >= {overlap} AND {start} <= {overlap} ORDER BY objectid ASC",
         151, "2025-01-07T07:00:00Z", 1),
    ]
    for case, predicate_order, expected_id, expected_start, expected_total in cases:
        selection = f"WHERE layer_id = 1 AND {predicate_order} LIMIT 1"
        sizes, (row,) = compare_projection(container, columns, selection, 1)
        objectid = struct.unpack(">q", row[0])[0]
        attributes = json.loads(row[2])
        total = struct.unpack(">q", row[3])[0]
        if (objectid, attributes, total) != (expected_id, {"observed_at": expected_start}, expected_total):
            raise ValueError(f"{case} returned unexpected ID, attribute or total: {objectid}, {attributes}, {total}")
        print(json.dumps({"case": case, **sizes, "vertices_per_polygon": vertices,
                          "objectid": objectid, "attributes": attributes, "total_count": total}))
        paged_sql = f"SELECT objectid, NULL::bytea, {columns} FROM polygons {selection}"
        first_sql = f"SELECT objectid, NULL::bytea, {projected} FROM polygons {selection}"
        first_bytes, first_rows = page(container, first_sql)
        if first_rows != [[row[0], None, row[2]]]:
            raise ValueError(f"{case} returned a different first feature")
        paged_plan = plan_rows(container, paged_sql)
        first_plan = plan_rows(container, first_sql)
        if not any(n["type"] == "WindowAgg" for n in paged_plan) or any(n["type"] == "WindowAgg" for n in first_plan):
            raise ValueError(f"{case} returned unexpected window plans")
        print(json.dumps({"case": case + "_first_match", "features": 1, "objectid": objectid,
                          "attributes": attributes, "baseline_bytes": sizes["candidate_bytes"],
                          "candidate_bytes": first_bytes, "baseline_plan": paged_plan, "candidate_plan": first_plan}))


def compare(container):
    query(container, """
        CREATE TABLE polygons AS
          SELECT i::bigint AS objectid, 1 AS layer_id,
                 ST_Buffer(ST_SetSRID(ST_MakePoint((i%20)*3,(i/20)*3),3857), 1, 128) AS geom,
                 jsonb_build_object('name','polygon-' || i) AS attrs FROM generate_series(1,400) i;
        CREATE INDEX ON polygons USING gist (geom);
        CREATE INDEX ON polygons (layer_id, objectid);
        ANALYZE polygons;
    """)
    selection = """
        WHERE layer_id = 1 AND geom && ST_MakeEnvelope(-2,-2,65,65,3857) ORDER BY objectid LIMIT 100
    """
    sizes, _ = compare_projection(container, "attrs", selection, 100)
    vertices = int(query(container, "SELECT ST_NPoints(geom) FROM polygons LIMIT 1"))
    print(json.dumps({**sizes, "vertices_per_polygon": vertices}))
    gml = "ST_AsGML(3, ST_ForcePolygonCCW(geom), 15, 1, NULL, 'geom.' || layer_id::text || '.' || objectid::text)"
    projected_name = "(CASE WHEN attrs ? 'name' THEN jsonb_build_object('name', attrs -> 'name') ELSE '{}'::jsonb END)::text"
    counted_columns = f"{projected_name}, COUNT(*) OVER() AS total_count"
    gml_sizes, rows = compare_projection(container, counted_columns, selection, 100, (gml, "NULL::text"))
    if any(struct.unpack(">q", row[3])[0] != 400 for row in rows):
        raise ValueError("WFS page returned an unexpected number of matches")
    print(json.dumps({"case": "wfs_attribute_only_gml", **gml_sizes, "vertices_per_polygon": vertices}))
    compare_wms(container, vertices)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f")
    image = parser.parse_args().image
    container = subprocess.check_output([
        "docker", "run", "--rm", "-d", "--network", "none", "--cpus=1", "--memory=384m",
        "--tmpfs", "/var/lib/postgresql/data", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image,
    ], text=True).strip()
    try:
        for _ in range(120):
            ready = subprocess.run([
                "docker", "exec", container, "psql", "-h", "localhost", "-U", "postgres", "-qAt",
                "-c", "SELECT postgis_version()",
            ], capture_output=True, check=False)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("PostGIS did not finish initializing")
        compare(container)
    finally:
        subprocess.run(["docker", "stop", container], stdout=subprocess.DEVNULL, check=True)


if __name__ == "__main__":
    main()
