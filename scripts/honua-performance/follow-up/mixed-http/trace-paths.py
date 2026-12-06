"""Capture feature and raster SQL for one untimed serial pass over each arm."""

import argparse
import datetime
import json
import re
import subprocess
import uuid
from pathlib import Path

from replay import connect, request
from workload import build


def validate(receipts):
    """Verify counts and SQL selectors for these two pinned builds and fixture."""
    counts = {
        "native_item": (2, 1),
        "native_conditional": (2, 1),
        "complex_page": (1, 1),
        "attributes": (1, 1),
        "point_pbf": (1, 1),
        "raster_samples": (12, 1),
        "raster_identify": (3, 3),
        "estimates": (2, 1),
        "wms_nearest": (6, 4),
        "wfs_attributes": (3, 3),
        "control_item_gml": (3, 3),
        "control_attributes_geometry": (1, 1),
        "control_wms_default": (2, 2),
        "control_wfs_geometry": (3, 3),
        "reference_wms_exact": (6, 4),
    }
    for index, arm in enumerate(("baseline", "candidate")):
        if counts.keys() != receipts[arm].keys():
            raise ValueError(f"{arm}: SQL receipt cases differ from workload")
        for case, expected in counts.items():
            count = len(receipts[arm][case]["queries"])
            if count != expected[index]:
                raise ValueError(
                    f"{arm} {case}: expected {expected[index]} SQL statements, found {count}"
                )

        def require(case, position, *fragments, arm_name=arm):
            query = receipts[arm_name][case]["queries"][position]
            for fragment in fragments:
                if fragment not in query:
                    raise ValueError(
                        f"{arm_name} {case}: missing {fragment!r} in statement {position + 1}"
                    )

        for case in ("native_item", "native_conditional"):
            for i in range(counts[case][index]):
                require(
                    case,
                    i,
                    '"objectid"::bigint AS objectid',
                    '"public"."bench_native_points"',
                )
        binary = "ST_AsBinary("
        geom = binary if arm == "baseline" else "NULL::bytea AS geometry"
        require(
            "complex_page",
            0,
            "ST_AsGeoJSON(ST_ForcePolygonCCW(geometry)",
            'FROM "features"',
        )
        require("attributes", 0, geom)
        require("control_attributes_geometry", 0, binary)
        require("point_pbf", 0, binary, '"public"."bench_points"')
        require("control_item_gml", 0, binary, '"public"."bench_points"')
        require("control_item_gml", 1, "COUNT(*)", '"public"."bench_points"')
        require("control_item_gml", 2, binary, '"public"."bench_points"')
        for case in ("wfs_attributes", "control_wfs_geometry"):
            require(case, 0, "COUNT(*)", '"public"."bench_polygons"')
            require(case, 1, geom if case == "wfs_attributes" else binary)
            require(case, 2, "COUNT(*)", '"public"."bench_polygons"')
        require("control_wms_default", 0, "MIN(", "event_time")
        require("control_wms_default", 1, binary)
        if arm == "baseline":
            require("estimates", 0, "COUNT(*)")
            require("estimates", 1, "ST_Extent(")
            require("raster_identify", 2, "rd.raster AS src")
            for offset in range(0, 12, 3):
                require("raster_samples", offset, "WITH candidate AS")
                require("raster_samples", offset + 1, "ST_SRID(")
                require("raster_samples", offset + 2, "rd.raster AS src")
        else:
            require("estimates", 0, "COUNT(*)", "ST_Extent(")
            require(
                "raster_identify",
                2,
                "rendered AS MATERIALIZED",
                "rd.band_count AS source_band_count",
            )
            require("raster_samples", 0, "native_raster AS MATERIALIZED", "ST_Value(")
            for case in ("wms_nearest", "reference_wms_exact"):
                require(case, 1, "NULL::bytea AS geometry", "ORDER BY")
                require(case, 2, "NULL::bytea AS geometry", "ORDER BY")
                require(case, 3, binary)


def capture(state, output):
    stack = json.loads((state / "stack.json").read_text())
    project = stack["project"]
    if not re.fullmatch(r"gb-mixed-http-[0-9a-f]{32}", project):
        raise ValueError("Expected a private mixed HTTP stack")
    fixture = json.loads((state / "fixture.json").read_text())
    cases, exact = build(fixture)
    db = project + "-postgis-honua-1"

    def pg(sql):
        return subprocess.check_output(
            [
                "docker",
                "exec",
                db,
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "geobench",
                "-d",
                "geobench",
                "-c",
                sql,
            ],
            text=True,
        ).strip()

    if (
        pg("SHOW log_statement") != "none"
        or pg("SHOW log_parameter_max_length") != "-1"
    ):
        raise ValueError("Unexpected starting log configuration")
    prefix = "gb_path_" + uuid.uuid4().hex
    since = datetime.datetime.now(datetime.UTC).isoformat()
    receipts = {}
    try:
        pg("ALTER SYSTEM SET log_parameter_max_length = 0")
        pg("ALTER SYSTEM SET log_statement = 'all'")
        pg("SELECT pg_reload_conf()")
        if (
            pg("SHOW log_statement") != "all"
            or pg("SHOW log_parameter_max_length") != "0"
        ):
            raise ValueError("Could not apply SQL trace settings")
        for arm, port in (
            ("baseline", stack["port"]),
            ("candidate", stack["candidatePort"]),
        ):
            conn = connect(f"http://localhost:{port}")
            etag = None
            receipts[arm] = {}
            try:
                for case in [*cases, exact]:
                    pg(f"SELECT '{prefix} {arm} {case.name}'")
                    status, mime, tag, body = request(conn, case, etag)
                    if case.name == "native_item":
                        etag = tag
                    if status != (304 if case.kind == "conditional" else 200):
                        raise ValueError(f"{arm} {case.name} returned {status}")
                    receipts[arm][case.name] = {
                        "status": status,
                        "mime": mime,
                        "bytes": len(body),
                        "queries": [],
                    }
            finally:
                conn.close()
        pg(f"SELECT '{prefix} end'")
    finally:
        pg("ALTER SYSTEM RESET log_statement")
        pg("ALTER SYSTEM RESET log_parameter_max_length")
        pg("SELECT pg_reload_conf()")
    if (
        pg("SHOW log_statement") != "none"
        or pg("SHOW log_parameter_max_length") != "-1"
    ):
        raise ValueError("Failed to restore previous logging")
    log = subprocess.check_output(
        ["docker", "logs", "--since", since, db], stderr=subprocess.STDOUT, text=True
    )
    blocks = re.split(
        r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ UTC \[\d+\] ", log, flags=re.MULTILINE
    )
    current = None
    relation = re.compile(
        r'\b(?:from|join)\s+(?:(?:"?public"?|"?honua"?)\.)?"?(?:bench_points|bench_polygons|bench_native_points|bench_encoded_polygons|features|raster_data)"?\b',
        re.IGNORECASE,
    )
    for block in blocks:
        sql = re.match(
            r"LOG:\s+(?:statement|execute [^:\n]+):\s*(.*)", block, re.DOTALL
        )
        if not sql:
            continue
        statement = " ".join(sql[1].split())
        marker = re.fullmatch(rf"SELECT '{prefix} (\w+)(?: (\w+))?'", statement)
        if marker:
            current = receipts[marker[1]][marker[2]] if marker[2] else None
        elif (
            current is not None
            and statement.upper().startswith(("SELECT", "WITH"))
            and relation.search(statement)
        ):
            current["queries"].append(statement)
    validate(receipts)
    output.write_text(json.dumps(receipts, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    capture(args.state, args.output)
