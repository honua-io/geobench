"""Versioned feature contract and PostGIS oracle. No oracle calls during load."""
import hashlib
import json
import re
from copy import deepcopy
from decimal import Decimal
from urllib.parse import urlencode

MODES = {
    "diagnostic": {"repetitions": 3, "warmup": 30, "measurement": 30},
    "comparison": {"repetitions": 5, "warmup": 180, "measurement": 120},
}
ARRIVAL_RATES = (10, 30, 60, 120, 240)
CONCURRENCY = (1, 10, 50, 100)
DRAIN_SECONDS = 35
GSR_CAPTURE_MAX_BYTES = 1024**3
BUDGET = {"cpus": 4, "memory_bytes": 4 * 1024**3, "source_connections": 6}
DEFAULT_VALIDATION_SAMPLE_RATE = 100
GEOSERVER_BASELINE_VERSION = "3.0.1"
GEOSERVER_EXTRA_JAVA_OPTS = "-Xms2g -Xmx2g -XX:+UseG1GC"
GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS = 50
NUMBER_MATCHED_POLICIES = ("Exact", "OmitWhenExpensive")
COMPRESSION_POLICIES = ("identity", "gzip", "br", "gzip,br")
SOURCE_TABLES = ("bench_points", "bench_parcels", "bench_roads", "bench_admin_boundaries")
WMS_TARGETS = {
    "honua": ("/ogc/services/default/wms", "default:bench_points"),
    "geoserver": ("/geoserver/wms", "geobench:bench_points"),
    "qgis": ("/ows/", "bench_points"),
}
CORPORA = {
    "v1": "config/feature-corpus-v1.json",
    "v2": "config/feature-corpus-v2.json",
    "raster": "config/raster-corpus-v1.json",
}
_SAFE_POLYGON_WKT = re.compile(r"^POLYGON\(\(\s*(?:-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?\s*,\s*){3,}-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?\s*\)\)$")
_EXPLICIT_HONUA_PROFILES = {
    "baseline": {},
    "count-jit-off": {"Database__DisableJitForSourceSpatialCounts": "true"},
    "serial-counts": {"Database__PreferSerialSourceSpatialCounts": "true"},
    "count-jit-off-serial-counts": {
        "Database__DisableJitForSourceSpatialCounts": "true",
        "Database__PreferSerialSourceSpatialCounts": "true",
    },
    "serial-reads": {"Database__PreferSerialBoundedSpatialReads": "true"},
    "count-jit-off-serial-reads": {
        "Database__DisableJitForSourceSpatialCounts": "true",
        "Database__PreferSerialBoundedSpatialReads": "true",
    },
    "serial-reads-counts": {
        "Database__PreferSerialBoundedSpatialReads": "true",
        "Database__PreferSerialSourceSpatialCounts": "true",
    },
    "count-jit-off-serial-reads-counts": {
        "Database__DisableJitForSourceSpatialCounts": "true",
        "Database__PreferSerialBoundedSpatialReads": "true",
        "Database__PreferSerialSourceSpatialCounts": "true",
    },
}
_SERIAL_DATABASE_DEFAULTS = {
    "Database__PreferSerialBoundedSpatialReads": "false",
    "Database__PreferSerialSourceSpatialCounts": "false",
}
# Newer servers can answer an unfiltered exact total from a value remembered on
# the database session, and do so by default. Baseline rows never use it.
REUSE_TABLE_TOTALS = "Database__ReuseTableTotals"
# Keep each explicit policy isolated when a newer server changes its defaults.
# Automatic planning is deliberately exercised with no planner overrides.
HONUA_PROFILES = {
    **{name: {**_SERIAL_DATABASE_DEFAULTS, REUSE_TABLE_TOTALS: "false", **flags}
       for name, flags in _EXPLICIT_HONUA_PROFILES.items()},
    "automatic-bounded": {REUSE_TABLE_TOTALS: "false"},
}
# These cache-assisted profiles share the planner policy of the profile they name.
CACHE_ASSISTED_PROFILES = {"remembered-totals": "baseline",
                           "automatic-bounded-remembered-totals": "automatic-bounded"}
HONUA_PROFILES.update({name: {**HONUA_PROFILES[base], REUSE_TABLE_TOTALS: "true"}
                       for name, base in CACHE_ASSISTED_PROFILES.items()})


def honua_planner_settings(profile):
    """Expected executed policies for the pinned source-query diagnostic."""
    if profile not in HONUA_PROFILES:
        raise ValueError(f"Unknown Honua planner profile: {profile}")
    profile = CACHE_ASSISTED_PROFILES.get(profile, profile)
    flags = ({key: "true" for key in _SERIAL_DATABASE_DEFAULTS}
             if profile == "automatic-bounded" else HONUA_PROFILES[profile])
    return {
        "count": {name for key, name in (
            ("Database__DisableJitForSourceSpatialCounts", "jit"),
            ("Database__PreferSerialSourceSpatialCounts", "max_parallel_workers_per_gather"),
        ) if flags.get(key) == "true"},
        "feature": ({"max_parallel_workers_per_gather"}
                    if flags.get("Database__PreferSerialBoundedSpatialReads") == "true" else set()),
    }


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode()).hexdigest()


def generator_budget(cpus=BUDGET["cpus"]):
    """One generator budget for every product; server/database limits stay fixed."""
    if type(cpus) is not int or cpus <= 0:
        raise ValueError("Generator CPUs must be a positive integer")
    return {"cpus": cpus, "memory_bytes": BUDGET["memory_bytes"]}


def validation_sample_rate(value=DEFAULT_VALIDATION_SAMPLE_RATE):
    """Positive integer N: 1-in-N timed requests run full JSON oracle validation."""
    if type(value) is not int or value <= 0:
        raise ValueError("Validation sample rate must be a positive integer")
    return value


def immutable_image(image):
    return bool(re.fullmatch(r"(?:[^\s]+@)?sha256:[0-9a-f]{64}", image))


def order_direction(request):
    direction = request.get("order", "asc")
    if direction not in ("asc", "desc"):
        raise ValueError("Unsupported feature ordering")
    return direction.upper()


def crs_srid(crs_value):
    normalized = str(crs_value or "EPSG:4326").upper()
    if normalized in ("EPSG:4326", "CRS:84", "OGC:CRS84") or normalized.endswith(("/4326", "/CRS84")):
        return 4326
    if normalized == "EPSG:3857" or normalized.endswith("/3857"):
        return 3857
    raise ValueError(f"Unsupported CRS: {crs_value}")


def crs_ogc_uri(crs_value):
    srid = crs_srid(crs_value)
    if srid == 3857:
        return "http://www.opengis.net/def/crs/EPSG/0/3857"
    return "http://www.opengis.net/def/crs/OGC/1.3/CRS84"


def _validate_polygon_wkt(wkt):
    cleaned = str(wkt or "").strip()
    if not _SAFE_POLYGON_WKT.fullmatch(cleaned):
        raise ValueError(f"Unsupported or unsafe polygon WKT: {wkt!r}")
    return cleaned


def _wkt_polygon_to_esri_json(wkt):
    cleaned = _validate_polygon_wkt(wkt)
    inner = cleaned[len("POLYGON(("):-2]
    ring = [[float(part) for part in pair.strip().split()] for pair in inner.split(",")]
    return json.dumps({"rings": [ring], "spatialReference": {"wkid": 4326}}, separators=(",", ":"))


def protocol_corpus(corpus, protocol):
    """Bind distance and units in the manifest before generating URLs or the oracle."""
    if protocol != "gsr" or corpus.get("version") != 2:
        return corpus
    result = deepcopy(corpus)
    for request in result["requests"]:
        if request["id"] == "buffer-distance":
            # FeatureServer accepts linear units. This separate GSR search is
            # deliberately not a conversion of the OGC planar degree radius.
            predicate = request["spatial_predicate"]
            if predicate.get("type") != "dwithin" or predicate.get("distance_deg") != 0.25:
                raise ValueError("Unexpected v2 distance predicate")
            del predicate["distance_deg"]
            predicate["distance_m"] = 25000
    return result


def oracle(corpus, sql):
    """sql executes against the isolated source database and returns JSON."""
    default_table = corpus.get("table", "bench_points")
    tables_meta = corpus.get("tables", {})
    requests = []
    for original in corpus["requests"]:
        request = dict(original)
        table = request.get("table", default_table)
        if table not in SOURCE_TABLES:
            raise ValueError(f"Unsupported source table: {table}")
        if "boundary_id" in request:
            x, y = sql(f"SELECT json_build_array(ST_X(geom),ST_Y(geom)) FROM public.{table} WHERE id={int(request['boundary_id'])}")
            request["bbox"] = [x, y, x + 0.000001, y + 0.000001]
        direction = order_direction(request)
        where = request.get("filter", "TRUE")
        if "bbox" in request:
            coords = ",".join(str(float(v)) for v in request["bbox"])
            bbox_srid = crs_srid(request.get("bbox_crs", "EPSG:4326"))
            envelope = (
                f"ST_Transform(ST_MakeEnvelope({coords},3857),4326)"
                if bbox_srid == 3857 else f"ST_MakeEnvelope({coords},4326)"
            )
            where += f" AND ST_Intersects(geom,{envelope})"
        predicate = request.get("spatial_predicate")
        if predicate:
            pred_type = predicate.get("type")
            if pred_type == "polygon_intersects":
                wkt = _validate_polygon_wkt(predicate.get("wkt"))
                where += f" AND ST_Intersects(geom,ST_GeomFromText('{wkt}',4326))"
            elif pred_type == "dwithin":
                lon, lat = (float(v) for v in predicate["point"])
                if ("distance_m" in predicate) == ("distance_deg" in predicate):
                    raise ValueError("dwithin requires exactly one distance unit")
                metres = "distance_m" in predicate
                dist = float(predicate["distance_m" if metres else "distance_deg"])
                if not 0 < dist < float("inf"):
                    raise ValueError("dwithin distance must be finite and positive")
                cast = "::geography" if metres else ""
                point = f"ST_SetSRID(ST_MakePoint({lon},{lat}),4326)"
                where += f" AND ST_DWithin(geom{cast},{point}{cast},{dist})"
            else:
                raise ValueError(f"Unsupported spatial predicate: {pred_type}")
        req_fields = (tables_meta.get(table) or {}).get("fields") or corpus["fields"]
        request["fields"] = req_fields
        fields = ",".join(req_fields)
        output_srid = crs_srid(request.get("output_crs", "EPSG:4326"))
        geom_expr = (
            "ST_AsGeoJSON(ST_Transform(geom,3857),3)::jsonb"
            if output_srid == 3857 else "ST_AsGeoJSON(geom,9)::jsonb"
        )
        req_limit = int(request.get("limit", corpus["limit"]))
        # Corpus is repository-owned SQL, never user-supplied request text.
        query = f"""WITH selected AS (
          SELECT id,{fields},{geom_expr} AS geometry
          FROM public.{table} WHERE {where} ORDER BY id {direction}
          LIMIT {req_limit} OFFSET {int(request.get('offset', 0))}
        ) SELECT json_build_object('features',COALESCE(jsonb_agg(to_jsonb(selected) ORDER BY id {direction}),'[]'::jsonb),
          'matched',(SELECT count(*) FROM public.{table} WHERE {where})) FROM selected"""
        request["expected"] = sql(query)
        requests.append(request)
    return {**corpus, "requests": requests}


def requires_exact_count(manifest):
    """Only OGC API Features promises numberMatched on a page of features.

    GSR feature queries request a page, not a separate returnCountOnly query.
    The oracle still checks page length, IDs, order, attributes and geometry.
    """
    return (manifest.get("protocol", "ogc") == "ogc"
            and manifest.get("number_matched_policy", "Exact") == "Exact")


def request_url(server, protocol, request, base, limit=100, corpus=None):
    if protocol == "wms":
        operation = request.get("operation", "GetMap")
        width = int(request.get("width", (corpus or {}).get("width", 256)))
        height = int(request.get("height", (corpus or {}).get("height", 256)))
        path, layer = WMS_TARGETS[server]
        params = {
            "SERVICE": "WMS",
            "VERSION": "1.3.0",
            "REQUEST": operation,
            "LAYERS": layer,
            "STYLES": "",
            "CRS": request.get("crs", "CRS:84"),
            "BBOX": ",".join(map(str, request["bbox"])),
            "WIDTH": width,
            "HEIGHT": height,
        }
        if operation == "GetFeatureInfo":
            params.update({
                "QUERY_LAYERS": layer,
                "INFO_FORMAT": "application/json",
                "I": int(request.get("i", width // 2)),
                "J": int(request.get("j", height // 2)),
                "FEATURE_COUNT": int(request.get("feature_count", 10)),
            })
        else:
            params.update({"FORMAT": "image/png", "TRANSPARENT": "true"})
        return base + path + "?" + urlencode(params)

    direction = order_direction(request)
    table = request.get("table", (corpus or {}).get("table", "bench_points"))
    table_meta = ((corpus or {}).get("tables") or {}).get(table, {})
    req_limit = int(request.get("limit", limit))
    output_srid = crs_srid(request.get("output_crs", "EPSG:4326"))
    bbox_srid = crs_srid(request.get("bbox_crs", "EPSG:4326"))
    predicate = request.get("spatial_predicate")

    if protocol == "ogc":
        honua_col = table_meta.get("honua_collection", "1")
        gs_layer = table_meta.get("geoserver_layer", f"geobench:{table}")
        path = (f"/ogc/features/collections/{honua_col}/items" if server == "honua" else
                f"/geoserver/ogc/features/v1/collections/{gs_layer}/items")
        params = {"f": "json", "limit": req_limit, "sortby": "id" if direction == "ASC" else "-id",
                  "offset" if server == "honua" else "startIndex": request.get("offset", 0)}
        cql_parts = []
        if request.get("filter"):
            cql_parts.append(request["filter"])
        if predicate:
            pred_type = predicate.get("type")
            if pred_type == "polygon_intersects":
                cql_parts.append(f"S_INTERSECTS(geom,{_validate_polygon_wkt(predicate.get('wkt'))})")
            elif pred_type == "dwithin":
                lon, lat = (float(v) for v in predicate["point"])
                dist = float(predicate["distance_deg"])
                # The oracle uses planar EPSG:4326 degrees. Honua's S_DWITHIN
                # measures metres on geography and GeoServer rejects it in CQL2.
                # The two distance spellings below keep the same inclusive radius.
                point = f"POINT({lon} {lat})"
                if server == "honua":
                    expr = f"ST_Distance(geom,CAST('SRID=4326;{point}','GEOMETRY'))"
                else:
                    expr = f"distance(geom,{point})"
                cql_parts.append(f"{expr} <= {dist}")
                # Both servers get the same candidate envelope. A matching
                # road must intersect it. Keep the exact predicate above and
                # the independent PostGIS oracle as the inclusion tests.
                if "bbox" not in request:
                    x, y, radius = (Decimal(str(v)) for v in (lon, lat, dist))
                    params["bbox"] = ",".join(map(str, (x - radius, y - radius, x + radius, y + radius)))
            else:
                raise ValueError(f"Unsupported spatial predicate: {pred_type}")
        if cql_parts:
            params.update({"filter": " AND ".join(cql_parts), "filter-lang": "cql2-text"})
        if "bbox" in request:
            params["bbox"] = ",".join(map(str, request["bbox"]))
            if bbox_srid != 4326:
                params["bbox-crs"] = crs_ogc_uri(request["bbox_crs"])
        if output_srid != 4326:
            params["crs"] = crs_ogc_uri(request["output_crs"])
    elif protocol == "gsr":
        # Service layer IDs are zero-based. OGC collection IDs are one-based.
        honua_col = table_meta.get("honua_gsr_layer")
        if server == "honua" and honua_col is None:
            honua_col = str(int(table_meta.get("honua_collection", "1")) - 1)
        if server == "geoserver":
            if table == "bench_points":
                gs_layer_id = table_meta.get("geoserver_gsr_layer", "0")
            else:
                gs_layer_id = table_meta.get("geoserver_gsr_layer")
                if gs_layer_id is None:
                    raise ValueError(f"Missing geoserver_gsr_layer mapping for table: {table}")
        else:
            gs_layer_id = table_meta.get("geoserver_gsr_layer", "0")
        path = (f"/rest/services/default/FeatureServer/{honua_col}/query" if server == "honua" else
                f"/geoserver/gsr/services/geobench/FeatureServer/{gs_layer_id}/query")
        params = {"f": "json", "where": request.get("filter", "1=1"), "outFields": "*",
                  "returnGeometry": "true", "outSR": output_srid, "orderByFields": "id " + direction,
                  "resultRecordCount": req_limit, "resultOffset": request.get("offset", 0)}
        if "bbox" in request:
            params.update({"geometry": ",".join(map(str, request["bbox"])), "inSR": bbox_srid,
                           "geometryType": "esriGeometryEnvelope", "spatialRel": "esriSpatialRelIntersects"})
        elif predicate:
            pred_type = predicate.get("type")
            if pred_type == "polygon_intersects":
                params.update({
                    "geometry": _wkt_polygon_to_esri_json(predicate.get("wkt")),
                    "inSR": 4326,
                    "geometryType": "esriGeometryPolygon",
                    "spatialRel": "esriSpatialRelIntersects",
                })
            elif pred_type == "dwithin":
                lon, lat = (float(v) for v in predicate["point"])
                if "distance_m" not in predicate or "distance_deg" in predicate:
                    raise ValueError("GeoServices REST requires a linear distance in metres")
                dist = float(predicate["distance_m"])
                if not 0 < dist < float("inf"):
                    raise ValueError("dwithin distance must be finite and positive")
                params.update({
                    "geometry": json.dumps({"x": lon, "y": lat, "spatialReference": {"wkid": 4326}}, separators=(",", ":")),
                    "inSR": 4326,
                    "geometryType": "esriGeometryPoint",
                    "distance": dist,
                    "units": "esriSRUnit_Meter",
                    "spatialRel": "esriSpatialRelIntersects",
                })
            else:
                raise ValueError(f"Unsupported spatial predicate: {pred_type}")
    else:
        raise ValueError(f"Unknown protocol: {protocol}")
    return base + path + "?" + urlencode(params)


def validate_plugin_jars(jars, gsr=False):
    """Require extension and core JARs from the same release/build version."""
    versions = {}
    for line in jars:
        match = re.search(r"/(gs-(?:main|ogcapi-features|gsr))-(.+)\.jar$", line)
        if match:
            if match[1] in versions:
                raise ValueError(f"Duplicate GeoServer core/plugin JAR: {match[1]}")
            versions[match[1]] = match[2]
    required = {"gs-main", "gs-ogcapi-features"} | ({"gs-gsr"} if gsr else set())
    if not required <= versions.keys() or len({versions[k] for k in required}) != 1:
        raise ValueError(f"Missing or incompatible GeoServer plugins: {versions}")
    if not gsr and any(term in versions["gs-main"].lower() for term in ("snapshot", "rc", "-m")):
        raise ValueError("Primary OGC profile requires a stable GeoServer release")
    return versions
