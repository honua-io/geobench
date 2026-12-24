#!/usr/bin/env python3
"""Capture lightweight response-shape samples alongside GeoBench runs.

The JSON records headers, sizes, hashes, and compact structural notes.
GEOBENCH_RETAIN_RASTER_PREFLIGHT=1 also saves private, bounded, decoded
aligned GeoTIFF responses alongside the audit for offline verification.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import runpy
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from contextlib import redirect_stderr
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import point_counts
from evidence_json import unique_json
from feature_contract import WMS_TARGETS
from point_query_evidence import SMALL
from raster_evidence import decoded_raster_pixels, raster_shape
from raster_preflight import MAX_TIFF_BYTES, retain
from raster_source_evidence import (
    aligned_bbox,
    aligned_difference,
    verify_source_window,
)
from tile_evidence import WMTS
from wcs_request import coverage_url

DEFAULT_IMAGE_SIZE = 256


@dataclass(frozen=True)
class ServerConfig:
    name: str
    base_url: str


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def selected_csv(name: str, default: str) -> set[str]:
    return {value.strip() for value in env(name, default).split(",") if value.strip()}


def bbox_lonlat_to_latlon(bbox: str) -> str:
    min_lon, min_lat, max_lon, max_lat = bbox.split(",", 3)
    return f"{min_lat},{min_lon},{max_lat},{max_lon}"


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def http_get(url: str, *, retained: bool = False, point: bool = False) -> tuple[int, str, bytes]:
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity"} if point else {})
    opener = urllib.request.build_opener(NoRedirect).open if retained or point else urllib.request.urlopen
    try:
        with opener(request, timeout=60) as response:
            if point and response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                raise ValueError("unexpected point response encoding")
            body = response.read(MAX_TIFF_BYTES + 1) if retained else response.read()
            if retained and len(body) > MAX_TIFF_BYTES:
                raise ValueError("oversized raster preflight response")
            return response.status, response.headers.get("Content-Type", ""), body
    except urllib.error.HTTPError as exc:
        with exc:
            body = exc.read() if exc.fp and not retained else b""
            return exc.code, (exc.headers.get("Content-Type", "") if exc.headers else ""), body


def http_get_json(url: str, *, point: bool = False) -> tuple[int, str, bytes, Any]:
    status, content_type, body = http_get(url, point=point)
    payload = None
    if body:
        try:
            payload = unique_json(body.decode("utf-8"), "response")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
    return status, content_type, body, payload


def lonlat_to_web_mercator(lon: float, lat: float) -> tuple[float, float]:
    origin_shift = 20037508.342789244
    clamped_lat = max(min(lat, 85.05112878), -85.05112878)
    x = lon * origin_shift / 180.0
    y = math.log(math.tan((90.0 + clamped_lat) * math.pi / 360.0)) / (math.pi / 180.0)
    y = y * origin_shift / 180.0
    return x, y


def reproject_bbox_4326_to_3857(bbox: str) -> str:
    min_lon, min_lat, max_lon, max_lat = map(float, bbox.split(","))
    min_x, min_y = lonlat_to_web_mercator(min_lon, min_lat)
    max_x, max_y = lonlat_to_web_mercator(max_lon, max_lat)
    return f"{min_x:.3f},{min_y:.3f},{max_x:.3f},{max_y:.3f}"


def first_point_from_geometry(geometry: Any) -> tuple[float, float] | None:
    if not isinstance(geometry, dict):
        return None
    if geometry.get("type") != "Point":
        return None
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list) or len(coordinates) < 2:
        return None
    try:
        return float(coordinates[0]), float(coordinates[1])
    except (TypeError, ValueError):
        return None


def collection_items_url(server: ServerConfig, collection: str) -> str | None:
    collection_id = urllib.parse.quote(collection, safe=":")
    if server.name == "honua":
        return f"{server.base_url}/ogc/features/collections/{collection_id}/items?limit=1"
    if server.name == "geoserver":
        return f"{server.base_url}/geoserver/ogc/features/v1/collections/{collection_id}/items?limit=1"
    return None


def discover_collection_point(server: ServerConfig, collection: str) -> tuple[float, float] | None:
    url = collection_items_url(server, collection)
    if not url:
        return None
    status, _content_type, _body, payload = http_get_json(url)
    if status != 200 or not isinstance(payload, dict):
        return None
    features = payload.get("features")
    if not isinstance(features, list):
        return None
    for feature in features:
        if not isinstance(feature, dict):
            continue
        point = first_point_from_geometry(feature.get("geometry"))
        if point is not None:
            return point
    return None


def bbox_around_point(lon: float, lat: float, delta: float = 0.02) -> str:
    return f"{lon - delta:.6f},{lat - delta:.6f},{lon + delta:.6f},{lat + delta:.6f}"


def top_level_keys(payload: Any) -> list[str]:
    if isinstance(payload, dict):
        return sorted(payload.keys())
    return []


def value_kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def metadata_flags(payload: Any, keys: list[str]) -> dict[str, bool]:
    if not isinstance(payload, dict):
        return {}
    return {key: key in payload for key in keys}


def first_value_type_map(values: dict[str, Any]) -> dict[str, str]:
    return {key: value_kind(values[key]) for key in sorted(values.keys())}


def normalized_feature_id(feature: dict[str, Any]) -> str | None:
    if not isinstance(feature, dict):
        return None
    feature_id = feature.get("id")
    if feature_id is None:
        properties = feature.get("properties")
        if isinstance(properties, dict):
            feature_id = properties.get("id")
    if feature_id is None:
        return None
    return str(feature_id)


def normalized_geoservices_id(feature: dict[str, Any]) -> str | None:
    attributes = feature.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}
    feature_id = (
        attributes.get("OBJECTID")
        or attributes.get("objectid")
        or attributes.get("id")
    )
    if feature_id is None:
        return None
    return str(feature_id)


def feature_shape(payload: Any) -> dict[str, Any]:
    features = []
    if isinstance(payload, dict):
        raw_features = payload.get("features")
        if isinstance(raw_features, list):
            features = raw_features

    first_feature = features[0] if features else {}
    if not isinstance(first_feature, dict):
        first_feature = {}

    properties = first_feature.get("properties")
    if not isinstance(properties, dict):
        properties = {}
    geometry = first_feature.get("geometry")
    if not isinstance(geometry, dict):
        geometry = {}

    feature_id = first_feature.get("id")
    if feature_id is None:
        feature_id = properties.get("id")

    if feature_id is None:
        feature_id_kind = "missing"
    elif isinstance(feature_id, bool):
        feature_id_kind = "boolean"
    elif isinstance(feature_id, (int, float)):
        feature_id_kind = "number"
    else:
        feature_id_kind = "string"

    summary = "; ".join(
        [
            f"top_keys={','.join(top_level_keys(payload)) or '-'}",
            f"features={len(features)}",
            f"first_id={feature_id_kind}",
            f"first_geom={geometry.get('type') or '-'}",
            f"first_props={','.join(sorted(properties.keys())[:8]) or '-'}",
        ]
    )

    flags = metadata_flags(
        payload,
        ["links", "numberMatched", "numberReturned", "timeStamp", "bbox", "crs", "type"],
    )
    feature_ids = [identifier for identifier in (normalized_feature_id(feature) for feature in features[:5]) if identifier]

    return {
        "top_level_keys": top_level_keys(payload),
        "feature_count": len(features),
        "first_feature_property_keys": sorted(properties.keys()),
        "first_feature_property_types": first_value_type_map(properties),
        "first_feature_geometry_type": geometry.get("type"),
        "first_feature_id_kind": feature_id_kind,
        "feature_id_sample": feature_ids,
        "metadata_flags": flags,
        "summary": summary,
    }


def geoservices_feature_shape(payload: Any) -> dict[str, Any]:
    features = []
    if isinstance(payload, dict):
        raw_features = payload.get("features")
        if not raw_features:
            raw_features = payload.get("results")
        if isinstance(raw_features, list):
            features = raw_features

    # Only treat provider-generated identity fields as aliases when every
    # feature proves the exact relationship to the fixture's source id.
    aliases = []
    rows = [feature.get("attributes", {}) for feature in features if isinstance(feature, dict)]
    points = [feature.get("geometry", {}) for feature in features if isinstance(feature, dict)]
    core_hash = None
    if (
        len(rows) == len(features) and rows
        and all(isinstance(row, dict) and type(row.get("id")) is int for row in rows)
        and all(isinstance(point, dict) and "x" in point and "y" in point for point in points)
    ):
        if all(type(row.get("objectid")) is int and row["objectid"] == row["id"] for row in rows):
            aliases.append("objectid")
        if all(row.get("synthetic_id") == f"bench_points.{row['id']}" for row in rows):
            aliases.append("synthetic_id")
        normalized = [
            ({k: v for k, v in row.items() if k not in aliases}, point["x"], point["y"])
            for row, point in zip(rows, points, strict=True)
        ]
        # Unordered comparison preserves duplicate counts and checks the
        # entire set of attributes and point coordinates, not just row 1.
        canonical = sorted(json.dumps(record, sort_keys=True) for record in normalized)
        core_hash = hashlib.sha256(json.dumps(canonical).encode()).hexdigest()

    first_feature = features[0] if features else {}
    if not isinstance(first_feature, dict):
        first_feature = {}

    attributes = first_feature.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}

    geometry = first_feature.get("geometry")
    if not isinstance(geometry, dict):
        geometry = {}

    geometry_type = "-"
    if "x" in geometry and "y" in geometry:
        geometry_type = "Point"
    elif "paths" in geometry:
        geometry_type = "Polyline"
    elif "rings" in geometry:
        geometry_type = "Polygon"

    feature_id = (
        attributes.get("OBJECTID")
        or attributes.get("objectid")
        or attributes.get("id")
    )
    if feature_id is None:
        feature_id_kind = "missing"
    elif isinstance(feature_id, bool):
        feature_id_kind = "boolean"
    elif isinstance(feature_id, (int, float)):
        feature_id_kind = "number"
    else:
        feature_id_kind = "string"

    summary = "; ".join(
        [
            f"top_keys={','.join(top_level_keys(payload)) or '-'}",
            f"features={len(features)}",
            f"first_id={feature_id_kind}",
            f"first_geom={geometry_type}",
            f"first_attrs={','.join(sorted(attributes.keys())[:8]) or '-'}",
        ]
    )

    flags = metadata_flags(
        payload,
        ["fields", "objectIdFieldName", "geometryType", "spatialReference", "exceededTransferLimit", "results", "features", "layers"],
    )
    feature_ids = [identifier for identifier in (normalized_geoservices_id(feature) for feature in features[:5]) if identifier]

    return {
        "top_level_keys": top_level_keys(payload),
        "feature_count": len(features),
        "verified_identity_aliases": aliases,
        "point_records_sha256": core_hash,
        "first_feature_property_keys": sorted(set(attributes) - set(aliases)),
        "first_feature_property_types": first_value_type_map({k: v for k, v in attributes.items() if k not in aliases}),
        "first_feature_geometry_type": geometry_type,
        "first_feature_id_kind": feature_id_kind,
        "feature_id_sample": feature_ids,
        "metadata_flags": flags,
        "summary": summary,
    }


def server_config(server: str) -> ServerConfig:
    server = server.lower()
    if server == "honua":
        return ServerConfig(
            "honua",
            env("HONUA_URL", f"http://localhost:{env('HONUA_PORT', '8081')}"),
        )
    if server == "geoserver":
        return ServerConfig(
            "geoserver",
            env("GEOSERVER_URL", f"http://localhost:{env('GEOSERVER_PORT', '8082')}"),
        )
    if server == "qgis":
        return ServerConfig(
            "qgis",
            env("QGIS_URL", f"http://localhost:{env('QGIS_PORT', '8083')}"),
        )
    raise ValueError(f"Unsupported server: {server}")


# Zero-jitter samples at the Tokyo OGC anchor and first WFS hotspot.
# Counts and complete short result sets come from data/small/generate.py,
# SQL SHA-256 152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276.
POINT_SQL = Path(__file__).resolve().parents[1] / "data/small/init.sql"
OGC_BBOXES = {
    "small": "139.6400,35.6400,139.7400,35.7400",
    "medium": "137.1900,33.1900,142.1900,38.1900",
    "large": "124.6900,20.6900,154.6900,50.6900",
}
WFS_BBOXES = {
    "small": "72.42699,-5.51242,72.52699,-5.41242",
    "medium": "69.97699,-7.96242,74.97699,-2.96242",
    "large": "57.47699,-20.46242,87.47699,9.53758",
}
# The first five seed rows are also the timed WFS hotspot anchors.
WFS_ANCHORS = {
    1: (72.47699, -5.462423), 2: (13.042113, 66.505049), 3: (-48.660416, -11.876474),
    4: (24.184819, 33.328855), 5: (-28.022412, -51.741398),
}
PAGE_OFFSETS = {"shallow": 100, "medium": 10_000, "deep": 90_000}
FILTER_COUNTS = {"equality": 9977, "range": 15_632, "like": 111}
POINT_COUNTS = {
    "attribute-filter": FILTER_COUNTS,
    "spatial-bbox": {"small": 4, "medium": 7603, "large": 12_877},
    "concurrent": {"bbox": 7603, **FILTER_COUNTS},
    "pagination": dict.fromkeys(PAGE_OFFSETS, 100_000),
    "wfs-getfeature": {"base": 100_000, "small": 1, "medium": 22, "large": 752},
    "wfs-filtered": FILTER_COUNTS,
}
SHORT_POINT_IDS = {
    ("spatial-bbox", "small"): [33236, 33308, 39615, 63777],
    ("wfs-getfeature", "small"): [1],
    ("wfs-getfeature", "medium"): [
        1, 153, 21634, 23110, 27718, 28143, 31899, 32566, 33316, 34373, 35079,
        36589, 43470, 44408, 46109, 56301, 56745, 74342, 77466, 77950, 90233, 99754,
    ],
}
POINT_TYPES = {
    "category": "string", "country_code": "string", "created_at": "string", "description": "string",
    "feature_name": "string", "id": "number", "population": "number", "priority": "number",
    "status": "string", "temperature": "number", "updated_at": "string",
}
CQL_FILTERS = {
    "equality": "category='park'",
    "range": "temperature >= 25.0 AND temperature <= 35.0",
    "like": r"feature_name LIKE 'feature\_548%'",
}
WFS_FILTERS = {
    "equality": (
        '<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0">'
        "<fes:PropertyIsEqualTo>"
        "<fes:ValueReference>category</fes:ValueReference>"
        "<fes:Literal>park</fes:Literal>"
        "</fes:PropertyIsEqualTo>"
        "</fes:Filter>"
    ),
    "range": (
        '<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0">'
        "<fes:PropertyIsBetween>"
        "<fes:ValueReference>temperature</fes:ValueReference>"
        "<fes:LowerBoundary><fes:Literal>25.0</fes:Literal></fes:LowerBoundary>"
        "<fes:UpperBoundary><fes:Literal>35.0</fes:Literal></fes:UpperBoundary>"
        "</fes:PropertyIsBetween>"
        "</fes:Filter>"
    ),
    "like": (
        '<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0">'
        '<fes:PropertyIsLike wildCard="%" singleChar="_" escapeChar="\\">'
        "<fes:ValueReference>feature_name</fes:ValueReference>"
        "<fes:Literal>feature\\_548%</fes:Literal>"
        "</fes:PropertyIsLike>"
        "</fes:Filter>"
    ),
}


def point_bbox(suite: str, scenario: str) -> str | None:
    if suite == "wfs-getfeature":
        return WFS_BBOXES.get(scenario)
    if suite == "concurrent" and scenario == "bbox":
        return OGC_BBOXES["medium"]
    return OGC_BBOXES.get(scenario) if suite == "spatial-bbox" else None


def point_bounds(suite: str, scenario: str) -> tuple[float, ...]:
    """GeoJSON and the SQL fixture both use longitude, latitude regardless of WFS request axis order."""
    bbox = point_bbox(suite, scenario) or "-180,-90,180,90"
    return tuple(map(float, bbox.split(",")))


def point_request(server: ServerConfig, suite: str, scenario: str, offset: int | None = None) -> dict[str, str]:
    honua = server.name == "honua"
    bbox = point_bbox(suite, scenario)
    if server.name == "qgis" and (suite, scenario) == ("wfs-getfeature", "base"):
        project = urllib.parse.quote(env("QGIS_MAP_PATH", "") or "/etc/qgisserver/geobench.qgs", safe="")
        url = (f"{server.base_url}/ows/?MAP={project}&SERVICE=WFS&VERSION=1.1.0&REQUEST=GetFeature&TYPENAME=bench_points"
               "&MAXFEATURES=100&OUTPUTFORMAT=application%2Fvnd.geo%2Bjson")
        return {"family": "feature", "protocol": "wfs", "suite": suite, "request": scenario, "url": url}
    if server.name == "qgis" and suite == "pagination":
        offset = PAGE_OFFSETS[scenario] if offset is None else offset
        url = f"{server.base_url}/wfs3/collections/bench_points/items?f=json&limit=100&offset={offset}&SORTBY=id"
        return {"family": "feature", "protocol": "ogc-api", "suite": suite, "request": scenario, "url": url}
    if server.name == "qgis":
        raise ValueError(f"No QGIS point request for {suite}/{scenario}")
    if suite.startswith("wfs-"):
        protocol = "wfs"
        path, layer = ("/wfs", "bench_points") if honua else ("/geoserver/wfs", "geobench:bench_points")
        url = (f"{server.base_url}{path}?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature"
               f"&TYPENAMES={urllib.parse.quote(layer)}&COUNT=100&OUTPUTFORMAT=application%2Fjson")
        if bbox:
            url += "&BBOX=" + (bbox_lonlat_to_latlon(bbox) if honua else bbox + ",EPSG:4326")
        elif suite == "wfs-filtered":
            url += "&FILTER=" + urllib.parse.quote(WFS_FILTERS[scenario], safe="")
    else:
        protocol = "ogc-api"
        path = "/ogc/features/collections/1" if honua else "/geoserver/ogc/features/v1/collections/geobench:bench_points"
        url = f"{server.base_url}{path}/items?f=json&limit=100"
        if bbox:
            url += "&bbox=" + bbox
        elif suite == "pagination":
            offset = PAGE_OFFSETS[scenario] if offset is None else offset
            url += f"&{'offset' if honua else 'startIndex'}={offset}&sortby=id"
        else:
            url += "&filter=" + urllib.parse.quote(CQL_FILTERS[scenario], safe="'") + "&filter-lang=cql2-text"
    return {"family": "feature", "protocol": protocol, "suite": suite, "request": scenario, "url": url}


def page_offset(scenario: str, controls: Mapping[str, Any]) -> int:
    """Match pagination.js, including an explicit zero and the safe-integer bound."""
    key = f"PAGINATION_{scenario.upper()}_OFFSET"
    raw = controls.get(key)
    if raw is None or raw == "":
        return PAGE_OFFSETS[scenario]
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal() or int(raw) > 2**53 - 1:
        raise ValueError(f"Invalid {key}")
    return int(raw)


def point_requests(server: ServerConfig, suite: str) -> list[dict[str, str]]:
    scenarios = POINT_COUNTS[suite]
    key = "CONCURRENT_WORKLOADS" if suite == "concurrent" else suite.upper().replace("-", "_") + "_SCENARIOS"
    selected = selected_csv(key, ",".join(scenarios))
    requests = []
    for scenario in scenarios:
        if scenario in selected:
            offset = page_offset(scenario, os.environ) if suite == "pagination" else None
            requests.append(point_request(server, suite, scenario, offset))
    return requests


def matches_point_id(value: Any, identifier: int) -> bool:
    return str(value) in (str(identifier), f"bench_points.{identifier}", f"default.bench_points.{identifier}")


def point_matches_scenario(
    xy: list[float], props: dict[str, Any], scenario: str, bounds: tuple[float, ...], *, tolerance: float = 0.0,
) -> bool:
    """Apply the same filters to response rows and source rows. SQL bounds are exact."""
    x, y = xy
    west, south, east, north = bounds
    if not (-180 <= x <= 180 and -90 <= y <= 90
            and west - tolerance <= x <= east + tolerance and south - tolerance <= y <= north + tolerance):
        return False
    if scenario == "equality":
        return props["category"] == "park"
    if scenario == "range":
        return 25 <= props["temperature"] <= 35
    if scenario == "like":
        return props["feature_name"].startswith("feature_548")
    return True


def valid_point_id(feature: Any, scenario: str, bounds: tuple[float, ...]) -> int | None:
    """Check every returned row, using the source id independent of protocol namespaces."""
    if not isinstance(feature, dict) or feature.get("type") != "Feature":
        return None
    props = feature.get("properties")
    geom = feature.get("geometry")
    if not isinstance(props, dict) or first_value_type_map(props) != POINT_TYPES:
        return None
    if not isinstance(geom, dict) or geom.get("type") != "Point":
        return None
    coords = geom.get("coordinates")
    if not isinstance(coords, list) or len(coords) != 2 or any(value_kind(c) != "number" for c in coords):
        return None
    if not point_matches_scenario(coords, props, scenario, bounds, tolerance=0.0001):
        return None
    identifier = props["id"]
    if type(identifier) is not int or not 1 <= identifier <= 100_000 or props["feature_name"] != f"feature_{identifier}":
        return None
    if not matches_point_id(feature.get("id"), identifier):
        return None
    if identifier in WFS_ANCHORS:
        x, y = coords
        lon, lat = WFS_ANCHORS[identifier]
        if abs(x - lon) > 0.0001 or abs(y - lat) > 0.0001:
            return None
    if (type(props["priority"]) is not int or type(props["population"]) is not int
            or not math.isfinite(props["temperature"])):
        return None
    return identifier


@cache
def point_fixture_rows(pin: str, *, replay: bool = False) -> tuple[bytes, ...]:
    """Index the pinned COPY rows by SERIAL order. Only replay may regenerate missing SQL."""
    if pin != SMALL:
        raise ValueError("Unknown point fixture")
    try:
        data = POINT_SQL.read_bytes()
    except FileNotFoundError:
        if not replay:
            raise
        with tempfile.TemporaryDirectory() as tmp:
            sql = Path(tmp) / "init.sql"
            with redirect_stderr(io.StringIO()):
                runpy.run_path(str(POINT_SQL.with_name("generate.py")))["generate"](sql, 100_000)
            data = sql.read_bytes()
    if sha256_bytes(data) != pin:
        raise ValueError("Point fixture differs from the pinned campaign data")
    # Decode only the sampled rows, outside timed requests.
    return tuple(line for line in data.splitlines() if line.startswith(b"feature_"))


def point_record_digest(xy: list[float], properties: dict[str, Any]) -> str | None:
    """Hash source fields, ignoring protocol-specific IDs, metadata and serialization."""
    # The fixture stores coordinates at six decimal places and timestamps in UTC.
    coordinates = tuple(round(c * 1_000_000) for c in xy)
    props = properties.copy()
    props["temperature"] = float(props["temperature"]) or 0.0
    for field in ("created_at", "updated_at"):
        try:
            stamp = datetime.fromisoformat(props[field])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            props[field] = stamp.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            return None
    record = json.dumps([coordinates, props], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256_bytes(record.encode())


def point_fixture_record(rows: tuple[bytes, ...], identifier: int) -> tuple[list[float], dict[str, Any]]:
    """Read one row in the COPY column order emitted by data/small/generate.py."""
    if not 1 <= identifier <= len(rows):
        raise ValueError("Point ID outside pinned SQL")
    (name, category, status, priority, temperature, population, created, updated,
     country, description, geom) = rows[identifier - 1].decode().split("\t")
    coords = point_counts.POINT.fullmatch(geom)
    if not coords or name != f"feature_{identifier}":
        raise ValueError("Unexpected point row in pinned SQL")
    return list(map(float, coords.groups())), {
        "id": identifier, "feature_name": name, "category": category, "status": status,
        "priority": int(priority), "temperature": float(temperature), "population": int(population),
        "created_at": created, "updated_at": updated, "country_code": country, "description": description,
    }


def point_fixture_digest(
    rows: tuple[bytes, ...], identifier: int, scenario: str, bounds: tuple[float, ...],
) -> str | None:
    xy, props = point_fixture_record(rows, identifier)
    if not point_matches_scenario(xy, props, scenario, bounds):
        return None
    digest = point_record_digest(xy, props)
    if digest is None:
        raise ValueError("Invalid timestamp in pinned SQL")
    return digest


def checked_point_digest(
    feature: dict[str, Any], rows: tuple[bytes, ...] | None, scenario: str, bounds: tuple[float, ...],
) -> str | None:
    props = feature["properties"]
    digest = point_record_digest(feature["geometry"]["coordinates"], props)
    if rows is not None and digest != point_fixture_digest(rows, props["id"], scenario, bounds):
        return None
    return digest


def point_shape(payload: Any, suite: str, scenario: str) -> dict[str, Any]:
    if (not isinstance(payload, dict) or payload.get("type") != "FeatureCollection"
            or "error" in payload or "exceptions" in payload):
        return {}
    features = payload.get("features")
    if not isinstance(features, list):
        return {}
    bounds = point_bounds(suite, scenario)
    pin = env("GEOBENCH_POINT_FIXTURE_SHA256", "")
    source = point_fixture_rows(pin) if pin else None
    ids = [valid_point_id(feature, scenario, bounds) for feature in features]
    return {
        "number_matched": payload.get("numberMatched"),
        "number_returned": payload.get("numberReturned"),
        **({"total_features": payload["totalFeatures"]} if "totalFeatures" in payload else {}),
        "point_ids": ids,
        **({"point_fixture_sha256": pin} if pin else {}),
        "point_record_sha256_by_id": {
            str(i): checked_point_digest(feature, source, scenario, bounds)
            for i, feature in zip(ids, features, strict=True) if i is not None
        },
    }


def feature_requests(server: ServerConfig, enabled_tests: list[str]) -> list[dict[str, str]]:
    if server.name in ("honua", "geoserver"):
        return [probe for suite in POINT_COUNTS if suite in enabled_tests for probe in point_requests(server, suite)]
    requests = []
    if any(suite in enabled_tests for suite in ("attribute-filter", "spatial-bbox", "concurrent")):
        base = f"{server.base_url}/wfs3/collections/bench_points/items"
        requests.extend([
            {"family": "feature", "protocol": "ogc-api", "suite": "attribute-filter", "request": "base-read", "url": base + "?limit=100"},
            {"family": "feature", "protocol": "ogc-api", "suite": "spatial-bbox", "request": "small", "url": base + "?limit=100&bbox=139.2325,35.2325,139.3325,35.3325"},
        ])
    if "pagination" in enabled_tests:
        deep_offset = "90000"
        base = f"{server.base_url}/wfs3/collections/bench_points/items"
        requests.extend([
            {"family": "feature", "protocol": "ogc-api", "suite": "pagination", "request": "deep", "url": base + f"?limit=100&offset={deep_offset}&SORTBY=id"},
        ])
    if "wfs-getfeature" in enabled_tests:
        sample_bbox = "139.2325,35.2325,139.3325,35.3325"
        map_path = urllib.parse.quote(env("QGIS_MAP_PATH", "/etc/qgisserver/geobench.qgs"))
        base = f"{server.base_url}/ows/"
        requests.extend([
            {"family": "feature", "protocol": "wfs", "suite": "wfs-getfeature", "request": "base", "url": base + "?MAP=" + map_path + "&SERVICE=WFS&VERSION=1.1.0&REQUEST=GetFeature&TYPENAME=bench_points&MAXFEATURES=100&OUTPUTFORMAT=application/vnd.geo+json"},
            {"family": "feature", "protocol": "wfs", "suite": "wfs-getfeature", "request": "small-bbox", "url": base + f"?MAP={map_path}&SERVICE=WFS&VERSION=1.1.0&REQUEST=GetFeature&TYPENAME=bench_points&MAXFEATURES=100&BBOX={sample_bbox}&OUTPUTFORMAT=application/vnd.geo+json"},
        ])
    return requests


def wms_target(server: ServerConfig) -> tuple[str, str]:
    """Use the same path, layer and QGIS project overrides as the timed k6 suites."""
    default_path, default_layer = WMS_TARGETS[server.name]
    prefix = server.name.upper()
    path = env(f"{prefix}_WMS_PATH", "") or default_path
    layer = env(f"{prefix}_WMS_LAYER", "") or default_layer
    base = f"{server.base_url}{path}?"
    if server.name == "qgis":
        project = env("QGIS_MAP_PATH", "") or "/etc/qgisserver/geobench.qgs"
        base += f"MAP={urllib.parse.quote(project)}&"
    return base + "SERVICE=WMS&VERSION=1.3.0", urllib.parse.quote(layer, safe=":")


def wms_getfeatureinfo_requests(server: ServerConfig) -> list[dict[str, str]]:
    if server.name not in WMS_TARGETS:
        return []
    base, layer = wms_target(server)
    sample_bbox_4326 = "139.2325,35.2325,139.3325,35.3325"
    return [
        {
            "family": "feature",
            "protocol": "wms",
            "suite": "wms-getfeatureinfo",
            "request": "small",
            "url": (
                f"{base}&REQUEST=GetFeatureInfo&LAYERS={layer}&STYLES=&QUERY_LAYERS={layer}"
                f"&CRS=CRS:84&BBOX={sample_bbox_4326}&WIDTH={DEFAULT_IMAGE_SIZE}&HEIGHT={DEFAULT_IMAGE_SIZE}"
                "&INFO_FORMAT=application/json&I=128&J=128&FEATURE_COUNT=10"
            ),
        }
    ]


def wms_filtered_requests(server: ServerConfig) -> list[dict[str, str]]:
    fixtures = [
        {
            "request": "equality",
            "bbox_4326": "146.5040,-38.5760,151.5040,-33.5760",
            "ogc_xml": (
                "<Filter xmlns=\"http://www.opengis.net/ogc\">"
                "<PropertyIsEqualTo>"
                "<PropertyName>category</PropertyName>"
                "<Literal>park</Literal>"
                "</PropertyIsEqualTo>"
                "</Filter>"
            ),
            "fes20_xml": (
                "<fes:Filter xmlns:fes=\"http://www.opengis.net/fes/2.0\">"
                "<fes:PropertyIsEqualTo>"
                "<fes:ValueReference>category</fes:ValueReference>"
                "<fes:Literal>park</fes:Literal>"
                "</fes:PropertyIsEqualTo>"
                "</fes:Filter>"
            ),
        },
        {
            "request": "range",
            "bbox_4326": "-47.8625,-24.7825,-42.8625,-19.7825",
            "ogc_xml": (
                "<Filter xmlns=\"http://www.opengis.net/ogc\">"
                "<PropertyIsBetween>"
                "<PropertyName>temperature</PropertyName>"
                "<LowerBoundary><Literal>24.968923912383616</Literal></LowerBoundary>"
                "<UpperBoundary><Literal>34.968923912383616</Literal></UpperBoundary>"
                "</PropertyIsBetween>"
                "</Filter>"
            ),
            "fes20_xml": (
                "<fes:Filter xmlns:fes=\"http://www.opengis.net/fes/2.0\">"
                "<fes:PropertyIsBetween>"
                "<fes:ValueReference>temperature</fes:ValueReference>"
                "<fes:LowerBoundary><fes:Literal>24.968923912383616</fes:Literal></fes:LowerBoundary>"
                "<fes:UpperBoundary><fes:Literal>34.968923912383616</fes:Literal></fes:UpperBoundary>"
                "</fes:PropertyIsBetween>"
                "</fes:Filter>"
            ),
        },
        {
            "request": "like",
            "bbox_4326": "139.6637,35.6637,144.6637,40.6637",
            "ogc_xml": (
                "<Filter xmlns=\"http://www.opengis.net/ogc\">"
                "<PropertyIsLike wildCard=\"%\" singleChar=\"_\" escape=\"\\\\\">"
                "<PropertyName>feature_name</PropertyName>"
                "<Literal>feature_548%</Literal>"
                "</PropertyIsLike>"
                "</Filter>"
            ),
            "fes20_xml": (
                "<fes:Filter xmlns:fes=\"http://www.opengis.net/fes/2.0\">"
                "<fes:PropertyIsLike wildCard=\"%\" singleChar=\"_\" escapeChar=\"\\\\\">"
                "<fes:ValueReference>feature_name</fes:ValueReference>"
                "<fes:Literal>feature_548%</fes:Literal>"
                "</fes:PropertyIsLike>"
                "</fes:Filter>"
            ),
        },
    ]

    if server.name not in ("honua", "geoserver"):
        return []
    base, layer = wms_target(server)
    xml_key = "fes20_xml" if server.name == "honua" else "ogc_xml"
    encoding = env("WMS_FILTERED_ENCODING", "xml")
    if encoding not in ("xml", "cql"):
        raise ValueError("WMS_FILTERED_ENCODING must be xml or cql")
    cql = {
        "equality": "category = 'park'",
        "range": "temperature BETWEEN 24.968923912383616 AND 34.968923912383616",
        "like": "feature_name LIKE 'feature_548%'",
    }

    def filter_query(fixture):
        if encoding == "cql":
            return "&CQL_FILTER=" + urllib.parse.quote(cql[fixture["request"]])
        return "&FILTER=" + urllib.parse.quote(fixture[xml_key])

    return [
        {
            "family": "raster",
            "protocol": "wms",
            "suite": "wms-filtered",
            "request": fixture["request"],
            "url": (
                f"{base}&REQUEST=GetMap&LAYERS={layer}&STYLES=&CRS=CRS:84"
                f"&BBOX={fixture['bbox_4326']}&WIDTH={DEFAULT_IMAGE_SIZE}&HEIGHT={DEFAULT_IMAGE_SIZE}"
                "&FORMAT=image/png&TRANSPARENT=true"
                + filter_query(fixture)
            ),
        }
        for fixture in fixtures
    ]


def wmts_requests(server: ServerConfig) -> list[dict[str, str]]:
    if server.name not in ("geoserver", "honua"):
        return []
    honua = server.name == "honua"
    path = env("HONUA_WMTS_PATH", "/ogc/services/default/wmts") if honua else "/geoserver/gwc/service/wmts"
    grid = env("HONUA_WMTS_TILE_MATRIX_SET", "WebMercatorQuad") if honua else env("GEOSERVER_WMTS_TILE_MATRIX_SET", "EPSG:900913")
    prefix = os.getenv("HONUA_WMTS_TILE_MATRIX_PREFIX", "") if honua else grid + ":"
    selected = selected_csv("WMTS_SCENARIOS", ",".join(WMTS)) if env("WMTS_SCENARIOS", "") else set(WMTS)
    params = {
        "SERVICE": "WMTS",
        "VERSION": "1.0.0",
        "REQUEST": "GetTile",
        "LAYER": env("HONUA_WMTS_LAYER", "default:bench_points") if honua else env("GEOSERVER_WMTS_LAYER", "geobench:bench_points"),
        "STYLE": "default" if honua else "",
        "TILEMATRIXSET": grid,
    }
    return [
        {
            "family": "raster",
            "protocol": "wmts",
            "suite": "wmts",
            "request": level,
            "url": f"{server.base_url}{path}?" + urllib.parse.urlencode({
                **params, "TILEMATRIX": prefix + level[1:], "TILECOL": x, "TILEROW": y, "FORMAT": "image/png",
            }),
        }
        for level, (x, y) in WMTS.items() if level in selected
    ]


def coverage_requests(server: ServerConfig, suite: str, explicit_nearest: bool = False) -> list[dict[str, Any]]:
    if server.name not in ("honua", "geoserver"):
        return []
    honua = server.name == "honua"
    cog = suite == "cog-export"
    sizes = {"small": 0.1, "medium": 5.0, "large": 30.0}
    if cog:
        sizes["hd512"] = 5.0
    scenario_env = "COG_EXPORT_SCENARIOS" if cog else "WCS_SCENARIOS"
    selected = selected_csv(scenario_env, ",".join(sizes)) if env(scenario_env, "") else set(sizes)
    sizes["native256"] = 12.8
    if not cog:
        sizes.update(source16=0.8, source384=19.2)
    mode = env("RASTER_WINDOW_MODE", "") or "moving"
    if mode not in ("moving", "aligned"):
        raise ValueError("RASTER_WINDOW_MODE must be moving or aligned")

    coverage = env("HONUA_WCS_COVERAGE" if honua else "GEOSERVER_WCS_COVERAGE", "")
    coverage = coverage or env("WCS_COVERAGE", "") or ("coverage_0" if honua else "geobench:bench_raster")
    export_format = (env("COG_EXPORT_FORMAT", "") or "png").lower()
    if export_format == "geotiff":
        export_format = "tiff"
    if cog and honua:
        service = env("HONUA_IMAGESERVER_ID", "") or env("HONUA_COG_SERVICE_ID", "") or env("HONUA_SERVICE_NAME", "default")
        path = f"/rest/services/{urllib.parse.quote(service, safe='')}/ImageServer/exportImage"
        protocol = "imageserver"
    else:
        service = urllib.parse.quote(env("HONUA_SERVICE_NAME", "default"), safe="")
        path = (env("HONUA_WCS_PATH", "") or f"/ogc/services/{service}/wcs") if honua else "/geoserver/wcs"
        protocol = "wcs"
        if cog:
            request_format = "GeoTIFF" if export_format == "tiff" else "image/png"
        else:
            request_format = env("HONUA_WCS_FORMAT", "") if honua else ""
            request_format = request_format or env("WCS_FORMAT", "") or ("image/tiff" if honua else "GeoTIFF")

    # Use the formats required by the k6 checks independently of the HTTP content type.
    expected_format = "tiff" if not cog or export_format in ("tiff", "geotiff") else "png"
    requests = []
    for name, span in sizes.items():
        if name not in selected:
            continue
        fixed = mode == "aligned" or name == "native256"
        bbox = aligned_bbox(name) if fixed else bbox_around_point(139.2825, 35.2825, span / 2)
        size = 512 if name == "hd512" else DEFAULT_IMAGE_SIZE
        if protocol == "imageserver":
            params = {
                "bbox": bbox, "bboxSR": "4326", "imageSR": "4326",
                "size": f"{size},{size}", "format": export_format, "f": "image",
                "interpolation": "RSP_NearestNeighbor",
            }
            url = f"{server.base_url}{path}?{urllib.parse.urlencode(params)}"
        else:
            # GeoServer 3.0.2 pads the 2x2 crop with nodata under SCALESIZE.
            # A uniform factor gives the requested 256x256 grid from the same two source cells.
            scale = 128 if fixed and name == "small" and server.name == "geoserver" else None
            url = coverage_url(f"{server.base_url}{path}", server.name, coverage, bbox, size, size, request_format,
                               scale_factor=scale)
            if explicit_nearest:
                method = "nearest neighbor" if honua else "http://www.opengis.net/def/interpolation/OGC/1/nearest-neighbor"
                url += "&" + urllib.parse.urlencode({"INTERPOLATION": method})
        requests.append({
            "family": "raster", "protocol": protocol, "suite": suite, "request": name,
            "url": url, "window_mode": mode,
            "expected_format": expected_format, "expected_dimensions": {"width": size, "height": size},
        })
    return requests


def geoservices_identify_requests(server: ServerConfig) -> list[dict[str, str]]:
    if server.name == "honua":
        service = env("HONUA_GSR_SERVICE_ID", env("HONUA_SERVICE_NAME", "default"))
        layer = env("HONUA_GSR_LAYER_ID", env("HONUA_COLLECTION_ID", "1"))
        collection = env("HONUA_COLLECTION_ID", "1")
        base = f"{server.base_url}/rest/services/{service}/MapServer/identify"
    elif server.name == "geoserver":
        if env("GEOSERVER_GSR_ENABLED", "0") != "1":
            return []
        service = env("GEOSERVER_GSR_SERVICE", "geobench")
        layer = env("GEOSERVER_GSR_LAYER_ID", "0")
        collection = "geobench:bench_points"
        base = f"{server.base_url}/geoserver/gsr/services/{service}/MapServer/identify"
    else:
        return []

    lon, lat = discover_collection_point(server, collection) or (139.2825, 35.2825)
    geometry = f"{lon:.6f},{lat:.6f}"
    sample_bbox_4326 = bbox_around_point(lon, lat)
    return [
        {
            "family": "feature",
            "protocol": "geoservices-rest",
            "suite": "geoservices-identify",
            "request": "small",
            "url": (
                f"{base}?f=json&geometry={urllib.parse.quote(geometry)}&geometryType=esriGeometryPoint&sr=4326"
                f"&mapExtent={urllib.parse.quote(sample_bbox_4326)}&imageDisplay={DEFAULT_IMAGE_SIZE}"
                f"%2C{DEFAULT_IMAGE_SIZE}%2C96&tolerance=2&returnGeometry=true&layers=all%3A{urllib.parse.quote(layer)}"
            ),
        },
    ]


def raster_requests(server: ServerConfig, enabled_tests: list[str]) -> list[dict[str, str]]:
    requests: list[dict[str, str]] = []
    sample_bbox_4326 = "139.2325,35.2325,139.3325,35.3325"
    sample_bbox_3857 = reproject_bbox_4326_to_3857(sample_bbox_4326)
    if server.name in WMS_TARGETS:
        base, layer = wms_target(server)
        for suite, request, crs, bbox in (
            ("wms-getmap", "small", "CRS:84", sample_bbox_4326),
            ("wms-reprojection", "small-3857", "EPSG:3857", sample_bbox_3857),
        ):
            if suite not in enabled_tests:
                continue
            requests.append(
                {
                    "family": "raster",
                    "protocol": "wms",
                    "suite": suite,
                    "request": request,
                    "url": (
                        f"{base}&REQUEST=GetMap&LAYERS={layer}&STYLES=&CRS={crs}&BBOX={bbox}"
                        f"&WIDTH={DEFAULT_IMAGE_SIZE}&HEIGHT={DEFAULT_IMAGE_SIZE}&FORMAT=image/png&TRANSPARENT=true"
                    ),
                }
            )
    export_path = None
    if server.name == "honua":
        service = env("HONUA_GSR_SERVICE_ID", env("HONUA_SERVICE_NAME", "default"))
        export_path = f"/rest/services/{urllib.parse.quote(service, safe='')}/MapServer/export"
    elif server.name == "geoserver" and env("GEOSERVER_GSR_ENABLED", "0") == "1":
        service = env("GEOSERVER_GSR_SERVICE", "geobench")
        export_path = f"/geoserver/gsr/services/{urllib.parse.quote(service, safe='')}/MapServer/export"
    if export_path and "geoservices-export" in enabled_tests:
        requests.append(
            {
                "family": "raster",
                "protocol": "geoservices-rest",
                "suite": "geoservices-export",
                "request": "small",
                "url": f"{server.base_url}{export_path}?bbox={sample_bbox_4326}&bboxSR=4326&imageSR=4326&size={DEFAULT_IMAGE_SIZE},{DEFAULT_IMAGE_SIZE}&format=png&transparent=true&f=image",
            }
        )
    return requests


def build_geoservices_query_url(base: str, params: dict[str, Any]) -> str:
    return base + "?" + urllib.parse.urlencode(params)


def geoservices_feature_requests(server: ServerConfig) -> list[dict[str, str]]:
    if server.name == "honua":
        base = (
            f"{server.base_url}/rest/services/"
            f"{env('HONUA_GSR_SERVICE_ID', env('HONUA_SERVICE_NAME', 'default'))}"
            f"/FeatureServer/{env('HONUA_GSR_LAYER_ID', env('HONUA_COLLECTION_ID', '1'))}/query"
        )
    elif server.name == "geoserver":
        base = (
            f"{server.base_url}/geoserver/gsr/services/"
            f"{env('GEOSERVER_GSR_SERVICE', 'geobench')}"
            f"/FeatureServer/{env('GEOSERVER_GSR_LAYER_ID', '0')}/query"
        )
    else:
        return []

    base_params = {
        "f": "json",
        "where": "1=1",
        "outFields": "*",
        "returnGeometry": "true",
        "outSR": "4326",
    }
    bbox = {
        "geometry": "139.5650,35.5650,139.8150,35.8150",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
    }

    return [
        {
            "family": "feature",
            "protocol": "geoservices-rest",
            "suite": "geoservices-query",
            "request": "small-bbox",
            "url": build_geoservices_query_url(base, {**base_params, **bbox}),
        },
    ]


def geoservices_diagnostic_requests(server: ServerConfig) -> list[dict[str, str]]:
    if server.name == "honua":
        base = (
            f"{server.base_url}/rest/services/"
            f"{env('HONUA_GSR_SERVICE_ID', env('HONUA_SERVICE_NAME', 'default'))}"
            f"/FeatureServer/{env('HONUA_GSR_LAYER_ID', env('HONUA_COLLECTION_ID', '1'))}/query"
        )
    elif server.name == "geoserver":
        base = (
            f"{server.base_url}/geoserver/gsr/services/"
            f"{env('GEOSERVER_GSR_SERVICE', 'geobench')}"
            f"/FeatureServer/{env('GEOSERVER_GSR_LAYER_ID', '0')}/query"
        )
    else:
        return []

    id_field = env("GEOSERVICES_DIAG_ID_FIELD", "") or ("id" if server.name == "honua" else "objectid")
    variants = [
        {
            "request": "medium-full",
            "params": {
                "f": "json",
                "where": "1=1",
                "outFields": "*",
                "returnGeometry": "true",
                "outSR": "4326",
                "geometry": "139.4400,35.4400,139.9400,35.9400",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            },
        },
        {
            "request": "medium-attrs-only",
            "params": {
                "f": "json",
                "where": "1=1",
                "outFields": "*",
                "returnGeometry": "false",
                "outSR": "4326",
                "geometry": "139.4400,35.4400,139.9400,35.9400",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            },
        },
        {
            "request": "medium-geom-oid",
            "params": {
                "f": "json",
                "where": "1=1",
                "outFields": id_field,
                "returnGeometry": "true",
                "outSR": "4326",
                "geometry": "139.4400,35.4400,139.9400,35.9400",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            },
        },
        {
            "request": "large-full",
            "params": {
                "f": "json",
                "where": "1=1",
                "outFields": "*",
                "returnGeometry": "true",
                "outSR": "4326",
                "geometry": "139.1900,35.1900,140.1900,36.1900",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            },
        },
        {
            "request": "large-attrs-only",
            "params": {
                "f": "json",
                "where": "1=1",
                "outFields": "*",
                "returnGeometry": "false",
                "outSR": "4326",
                "geometry": "139.1900,35.1900,140.1900,36.1900",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            },
        },
        {
            "request": "large-geom-oid",
            "params": {
                "f": "json",
                "where": "1=1",
                "outFields": id_field,
                "returnGeometry": "true",
                "outSR": "4326",
                "geometry": "139.1900,35.1900,140.1900,36.1900",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            },
        },
    ]

    return [
        {
            "family": "feature",
            "protocol": "geoservices-rest",
            "suite": "geoservices-query-diagnostics",
            "request": variant["request"],
            "url": build_geoservices_query_url(base, variant["params"]),
        }
        for variant in variants
    ]


def summarize_entry(entry: dict[str, Any], body: bytes, payload: Any | None) -> dict[str, Any]:
    summary = {
        "family": entry["family"],
        "protocol": entry["protocol"],
        "suite": entry["suite"],
        "request": entry["request"],
        "url": entry["url"],
        "status": entry["status"],
        "content_type": entry["content_type"],
        "bytes": len(body),
        "sha256": sha256_bytes(body),
    }

    if "window_mode" in entry:
        summary["window_mode"] = entry["window_mode"]

    if entry["family"] == "feature":
        if entry.get("protocol") == "geoservices-rest":
            summary.update(geoservices_feature_shape(payload))
        else:
            summary.update(feature_shape(payload))
            if entry["suite"] in POINT_COUNTS:
                summary.update(point_shape(payload, entry["suite"], entry["request"]))
    else:
        summary.update(raster_shape(body))
        if "expected_format" in entry:
            summary.update(expected_format=entry["expected_format"], expected_dimensions=entry["expected_dimensions"])
            valid = (
                entry["status"] == 200 and summary["image_format"] == entry["expected_format"]
                and summary["dimensions"] == entry["expected_dimensions"]
            )
            summary["raster_header_valid"] = valid
            if valid:
                summary["decoded_pixels"] = decoded_raster_pixels(body, summary["dimensions"], summary["image_format"])
            else:
                summary["decoded_pixels"] = {"status": "unverified", "reason": "response header mismatch"}
            summary["summary"] += f"; header_valid={valid}; pixels={summary['decoded_pixels']['status']}"

    return summary


def summarize_error(entry: dict[str, Any], error: str) -> dict[str, Any]:
    summary = {
        "family": entry["family"],
        "protocol": entry["protocol"],
        "suite": entry["suite"],
        "request": entry["request"],
        "url": entry["url"],
        "status": "error",
        "content_type": "",
        "bytes": 0,
        "sha256": "",
        "summary": f"error={error}",
    }
    if "window_mode" in entry:
        summary["window_mode"] = entry["window_mode"]
    if "expected_format" in entry:
        summary.update(
            expected_format=entry["expected_format"], expected_dimensions=entry["expected_dimensions"],
            raster_header_valid=False, decoded_pixels={"status": "unverified", "reason": "request failed"},
        )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture lightweight response-shape samples.")
    parser.add_argument("--server", required=True, choices=["honua", "geoserver", "qgis"])
    parser.add_argument("--tests", nargs="*", default=[], help="Selected benchmark tests")
    parser.add_argument("--output", required=True, help="Output JSON file")
    parser.add_argument("--explicit-wcs-nearest", action="store_true", help="Request nearest-neighbor interpolation in WCS KVP")
    args = parser.parse_args()

    server = server_config(args.server)
    enabled_tests = [test for test in args.tests if test]

    requests: list[dict[str, Any]] = feature_requests(server, enabled_tests)
    if "geoservices-query" in enabled_tests:
        requests.extend(geoservices_feature_requests(server))
    if "geoservices-query-diagnostics" in enabled_tests:
        requests.extend(geoservices_diagnostic_requests(server))
    if any(test in enabled_tests for test in ("wms-getmap", "wms-reprojection", "geoservices-export")):
        requests.extend(raster_requests(server, enabled_tests))
    if "wms-getfeatureinfo" in enabled_tests:
        requests.extend(wms_getfeatureinfo_requests(server))
    if "wms-filtered" in enabled_tests:
        requests.extend(wms_filtered_requests(server))
    if "wmts" in enabled_tests:
        requests.extend(wmts_requests(server))
    for suite in ("wcs", "cog-export"):
        if suite in enabled_tests:
            requests.extend(coverage_requests(server, suite, args.explicit_wcs_nearest))
    if "geoservices-identify" in enabled_tests:
        requests.extend(geoservices_identify_requests(server))

    raster_source = os.environ.get("GEOBENCH_RASTER_PATH")
    coverage_specs = [spec for spec in requests if spec.get("suite") in ("wcs", "cog-export")]
    save_tiffs = bool(coverage_specs) and os.environ.get("GEOBENCH_RETAIN_RASTER_PREFLIGHT") == "1"
    if save_tiffs and (not raster_source or len(requests) != len(coverage_specs)
                       or any(spec["window_mode"] != "aligned" or spec["expected_format"] != "tiff"
                              for spec in coverage_specs)):
        raise ValueError("private preflight retention requires only aligned GeoTIFFs and a staged source")
    controls = {}

    def fetch_control(url):
        reply = http_get(url, retained=True)
        if reply[0] == 200:
            controls[url] = reply[2]
        return reply

    aligned_samples = []
    entries = []
    for spec in requests:
        try:
            if spec["family"] == "feature":
                status, content_type, body, payload = http_get_json(
                    spec["url"], point=server.name != "qgis" and spec["suite"] in POINT_COUNTS
                )
                entry = {
                    **spec,
                    "status": status,
                    "content_type": content_type,
                }
                entries.append(summarize_entry(entry, body, payload))
            else:
                status, content_type, body = http_get(spec["url"], retained=True) if save_tiffs else http_get(spec["url"])
                entry = {
                    **spec,
                    "status": status,
                    "content_type": content_type,
                }
                summary = summarize_entry(entry, body, None)
                entries.append(summary)
                if raster_source and spec.get("window_mode") == "aligned" and summary.get("raster_header_valid"):
                    aligned_samples.append((summary, body))
        except Exception as exc:  # noqa: BLE001 - record each failed diagnostic request
            entries.append(summarize_error(spec, type(exc).__name__))

    output = {
        "server": server.name,
        "generated_at": datetime.now(UTC).isoformat(),
        "tests": enabled_tests,
        "entries": entries,
    }

    if raster_source and coverage_specs:
        output["raster_source"] = verify_source_window(
            Path(raster_source), coverage_specs, server.name, fetch_control if save_tiffs else http_get
        )
        windows = output["raster_source"].get("aligned_windows", {})
        for entry, body in aligned_samples:
            if difference := aligned_difference(Path(raster_source), windows.get(entry["request"], {}), entry, body):
                entry["source_difference"] = difference

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if save_tiffs:
        retain(output_path.parent, output, aligned_samples, controls)
    output_path.write_text(json.dumps(output, indent=2))
    print(f"Wrote {output_path} with {len(entries)} response-shape samples", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
