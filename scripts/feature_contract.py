"""Versioned feature contract and PostGIS oracle. No oracle calls during load."""
import hashlib
import json
import re
from urllib.parse import urlencode

MODES = {
    "diagnostic": {"repetitions": 3, "warmup": 30, "measurement": 30},
    "comparison": {"repetitions": 5, "warmup": 180, "measurement": 120},
}
ARRIVAL_RATES = (10, 30, 60, 120, 240)
CONCURRENCY = (1, 10, 50, 100)
DRAIN_SECONDS = 35
BUDGET = {"cpus": 4, "memory_bytes": 4 * 1024**3, "source_connections": 6}
DEFAULT_VALIDATION_SAMPLE_RATE = 100
GEOSERVER_BASELINE_VERSION = "3.0.1"
GEOSERVER_EXTRA_JAVA_OPTS = "-Xms2g -Xmx2g -XX:+UseG1GC"
GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS = 50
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
# Keep each explicit policy isolated when a newer server changes its defaults.
# Automatic planning is deliberately exercised with no environment overrides.
HONUA_PROFILES = {
    **{name: {**_SERIAL_DATABASE_DEFAULTS, **flags}
       for name, flags in _EXPLICIT_HONUA_PROFILES.items()},
    "automatic-bounded": {},
}


def honua_planner_settings(profile):
    """Expected executed policies for the pinned source-query diagnostic."""
    if profile not in HONUA_PROFILES:
        raise ValueError(f"Unknown Honua planner profile: {profile}")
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


def oracle(corpus, sql):
    """sql executes against the isolated source database and returns JSON."""
    requests = []
    for original in corpus["requests"]:
        request = dict(original)
        if "boundary_id" in request:
            x, y = sql(f"SELECT json_build_array(ST_X(geom),ST_Y(geom)) FROM public.bench_points WHERE id={int(request['boundary_id'])}")
            request["bbox"] = [x, y, x + 0.000001, y + 0.000001]
        direction = order_direction(request)
        where = request.get("filter", "TRUE")
        if "bbox" in request:
            coords = ",".join(str(float(v)) for v in request["bbox"])
            where += f" AND ST_Intersects(geom,ST_MakeEnvelope({coords},4326))"
        fields = ",".join(corpus["fields"])
        # Corpus is repository-owned SQL, never user-supplied request text.
        query = f"""WITH selected AS (
          SELECT id,{fields},ST_AsGeoJSON(geom,9)::jsonb AS geometry
          FROM public.bench_points WHERE {where} ORDER BY id {direction}
          LIMIT {int(corpus['limit'])} OFFSET {int(request.get('offset', 0))}
        ) SELECT json_build_object('features',COALESCE(jsonb_agg(to_jsonb(selected) ORDER BY id {direction}),'[]'::jsonb),
          'matched',(SELECT count(*) FROM public.bench_points WHERE {where})) FROM selected"""
        request["expected"] = sql(query)
        requests.append(request)
    return {**corpus, "requests": requests}


def request_url(server, protocol, request, base, limit=100):
    direction = order_direction(request)
    if protocol == "ogc":
        path = ("/ogc/features/collections/1/items" if server == "honua" else
                "/geoserver/ogc/features/v1/collections/geobench:bench_points/items")
        params = {"f": "json", "limit": limit, "sortby": "id" if direction == "ASC" else "-id",
                  "offset" if server == "honua" else "startIndex": request.get("offset", 0)}
        if request.get("filter"):
            params.update({"filter": request["filter"], "filter-lang": "cql2-text"})
        if "bbox" in request:
            params["bbox"] = ",".join(map(str, request["bbox"]))
    elif protocol == "gsr":
        path = ("/rest/services/default/FeatureServer/1/query" if server == "honua" else
                "/geoserver/gsr/services/geobench/FeatureServer/0/query")
        params = {"f": "json", "where": request.get("filter", "1=1"), "outFields": "*",
                  "returnGeometry": "true", "outSR": 4326, "orderByFields": "id " + direction,
                  "resultRecordCount": limit, "resultOffset": request.get("offset", 0)}
        if "bbox" in request:
            params.update({"geometry": ",".join(map(str, request["bbox"])), "inSR": 4326,
                           "geometryType": "esriGeometryEnvelope", "spatialRel": "esriSpatialRelIntersects"})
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
