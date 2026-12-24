#!/usr/bin/env python3
"""Generate a markdown comparison report from k6 result files.

Supports both:
- legacy k6 point-stream JSON (`k6 run --out json=...`)
- k6 summary JSON (`k6 run --summary-export=...`)
"""

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import summary_archive
import superseded_runs
import table_total_evidence
from benchmark_config import (
    NO_HIT_OBSERVED,
    OMITTED_TOTALS,
    PAGE_TRACKS,
    RASTER_TRACKS,
    cache_tier_mismatch,
    honua_lead_limit,
    omitted_totals,
    supports_test,
)
from error_bound import BOUNDED_METRICS
from error_budget import combine_counts
from error_disclosure import (
    disclosure_lines,
    invalid_rows,
    metric_cells,
    take_failed_cells,
    values_by_run,
)
from error_record import unsupported_cells
from identify_tolerance import REPORT_KEY, measured_unsupported, unmeasured_lines
from k6_results import (
    classifies_errors,
    client_pool_suffix,
    exit_status,
    integrity_failures,
    longest_request,
    measured_error_counts,
    rate_value,
    scored_successes,
    validation_failures,
)
from lookup_rows import SHARE, lookup_lines
from raster_source_evidence import audited_shape_entries, compare_raster_evidence
from raster_window import DRAIN_COUNTS, window_counts
from run_scores import median_bound, round_metric, run_bound
from tile_evidence import log_supports_tier

SERVERS = ("honua", "geoserver", "qgis")
CONCURRENT_LEVELS = ("1", "10", "50", "100")
CONCURRENT_WORKLOADS = (
    ("bbox", "bbox", "40%"),
    ("equality", "equality", "30%"),
    ("range", "range", "20%"),
    ("like", "like", "10%"),
)
CONCURRENT_WORKLOAD_PREFIX = "workload:"
CONCURRENT_WORKLOAD_LABELS = {
    "bbox": "bbox",
    "equality": "equality",
    "range": "range",
    "like": "like",
}
DEFAULT_CONCURRENT_MIX = {
    "bbox": 0.40,
    "equality": 0.30,
    "range": 0.20,
    "like": 0.10,
}
SPATIAL_CACHE_SENSITIVE_TESTS = {
    "spatial-bbox",
    "concurrent",
    "pagination",
    "wfs-getfeature",
    "wms-getmap",
    "wms-reprojection",
    "wms-getfeatureinfo",
    "wms-filtered",
    "wcs",
    "cog-export",
    "mvt-tiles",
    "geoservices-query",
    "geoservices-pbf",
    "geoservices-query-diagnostics",
    "geoservices-export",
    "geoservices-identify",
    "mixed-read-write",
    "rbac-rls",
}
TEST_DEFINITIONS = {
    "attribute-filter": {
        "group": "Common Standards: Feature",
        "heading": "### Attribute Filter",
        "first_column": "Query Type",
        "scenarios": [
            {"id": "equality", "label": "equality", "tag_key": "query_type", "tag_value": "equality"},
            {"id": "range", "label": "range", "tag_key": "query_type", "tag_value": "range"},
            {"id": "like", "label": "like", "tag_key": "query_type", "tag_value": "like"},
        ],
    },
    "spatial-bbox": {
        "group": "Common Standards: Feature",
        "heading": "### Spatial BBox",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "concurrent": {
        "group": "Common Standards: Feature",
        "heading": "### Concurrent (Mixed Workload)",
        "first_column": "VUs",
        "scenarios": [
            {"id": "1", "label": "1", "tag_key": "concurrency", "tag_value": "1"},
            {"id": "10", "label": "10", "tag_key": "concurrency", "tag_value": "10"},
            {"id": "50", "label": "50", "tag_key": "concurrency", "tag_value": "50"},
            {"id": "100", "label": "100", "tag_key": "concurrency", "tag_value": "100"},
        ],
    },
    "pagination": {
        "group": "Common Standards: Feature",
        "heading": "### OGC API Features Pagination",
        "first_column": "Page Depth",
        "scenarios": [
            {"id": "shallow", "label": "shallow", "tag_key": "page_depth", "tag_value": "shallow"},
            {"id": "medium", "label": "medium", "tag_key": "page_depth", "tag_value": "medium"},
            {"id": "deep", "label": "deep", "tag_key": "page_depth", "tag_value": "deep"},
        ],
    },
    "wms-getmap": {
        "group": "Common Standards: Raster",
        "heading": "### WMS GetMap",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "wms-reprojection": {
        "group": "Common Standards: Raster",
        "heading": "### WMS GetMap Reprojection",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "wfs-getfeature": {
        "group": "Secondary Standards",
        "heading": "### WFS GetFeature",
        "first_column": "Scenario",
        "scenarios": [
            {"id": "base", "label": "base read", "tag_key": "query_type", "tag_value": "base"},
            {"id": "small", "label": "small bbox", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium bbox", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large bbox", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "wfs-filtered": {
        "group": "Secondary Standards",
        "heading": "### WFS Filtered Queries",
        "first_column": "Query Type",
        "scenarios": [
            {"id": "equality", "label": "equality", "tag_key": "query_type", "tag_value": "equality"},
            {"id": "range", "label": "range", "tag_key": "query_type", "tag_value": "range"},
            {"id": "like", "label": "like", "tag_key": "query_type", "tag_value": "like"},
        ],
    },
    "wms-getfeatureinfo": {
        "group": "Secondary Standards",
        "heading": "### WMS GetFeatureInfo",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "wms-filtered": {
        "group": "Secondary Standards",
        "heading": "### WMS GetMap filtered",
        "first_column": "Query Type",
        "scenarios": [
            {"id": "equality", "label": "equality", "tag_key": "query_type", "tag_value": "equality"},
            {"id": "range", "label": "range", "tag_key": "query_type", "tag_value": "range"},
            {"id": "like", "label": "like", "tag_key": "query_type", "tag_value": "like"},
        ],
    },
    "wmts": {
        "group": "Secondary Standards",
        "heading": "### WMTS tile fetch",
        "first_column": "Tile Matrix",
        "scenarios": [
            {"id": "z0", "label": "z0", "tag_key": "tile_level", "tag_value": "z0"},
            {"id": "z1", "label": "z1", "tag_key": "tile_level", "tag_value": "z1"},
            {"id": "z2", "label": "z2", "tag_key": "tile_level", "tag_value": "z2"},
        ],
    },
    "wcs": {
        "group": "Secondary Standards",
        "heading": "### WCS GetCoverage",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
            {"id": "native256", "label": "native256 (repeated fixed window)", "tag_key": "bbox_size", "tag_value": "native256"},
            {"id": "source16", "label": "source16 (0.8° window)", "tag_key": "bbox_size", "tag_value": "source16"},
            {"id": "source384", "label": "source384 (19.2° window)", "tag_key": "bbox_size", "tag_value": "source384"},
        ],
    },
    "geoservices-query": {
        "group": "Supplemental Native Protocols",
        "heading": "### GeoServices REST FeatureServer/query",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "geoservices-query-diagnostics": {
        "group": "Supplemental Native Protocols",
        "heading": "### GeoServices REST Query Diagnostics",
        "first_column": "Variant",
        "scenarios": [
            {"id": "medium-full-1vu", "label": "medium full 1vu", "tag_key": "variant", "tag_value": "medium-full-1vu"},
            {"id": "medium-full-10vu", "label": "medium full 10vu", "tag_key": "variant", "tag_value": "medium-full-10vu"},
            {"id": "medium-attrs-10vu", "label": "medium attrs-only 10vu", "tag_key": "variant", "tag_value": "medium-attrs-10vu"},
            {"id": "medium-geom-oid-10vu", "label": "medium geom+oid 10vu", "tag_key": "variant", "tag_value": "medium-geom-oid-10vu"},
            {"id": "large-full-1vu", "label": "large full 1vu", "tag_key": "variant", "tag_value": "large-full-1vu"},
            {"id": "large-full-10vu", "label": "large full 10vu", "tag_key": "variant", "tag_value": "large-full-10vu"},
            {"id": "large-attrs-10vu", "label": "large attrs-only 10vu", "tag_key": "variant", "tag_value": "large-attrs-10vu"},
            {"id": "large-geom-oid-10vu", "label": "large geom+oid 10vu", "tag_key": "variant", "tag_value": "large-geom-oid-10vu"},
        ],
    },
    "geoservices-export": {
        "group": "Supplemental Native Protocols",
        "heading": "### GeoServices REST MapServer/export",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "geoservices-identify": {
        "group": "Supplemental Native Protocols",
        "heading": "### GeoServices REST MapServer/identify",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
        ],
    },
    "geoservices-pbf": {
        "group": "Supplemental Native Protocols",
        "heading": "### GeoServices REST FeatureServer/query (PBF)",
        "first_column": "Scenario",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
            {"id": "page1000", "label": "page1000", "tag_key": "bbox_size", "tag_value": "page1000"},
        ],
    },
    "mvt-tiles": {
        "group": "Modern Transfer & Raster",
        "heading": "### MVT Vector Tiles",
        "first_column": "Zoom Level",
        "scenarios": [
            {"id": "z4", "label": "z4", "tag_key": "tile_level", "tag_value": "z4"},
            {"id": "z8", "label": "z8", "tag_key": "tile_level", "tag_value": "z8"},
            {"id": "z12", "label": "z12", "tag_key": "tile_level", "tag_value": "z12"},
            {"id": "z14", "label": "z14", "tag_key": "tile_level", "tag_value": "z14"},
        ],
    },
    "cog-export": {
        "group": "Modern Transfer & Raster",
        "heading": "### COG / ImageServer Export",
        "first_column": "BBox Size",
        "scenarios": [
            {"id": "small", "label": "small", "tag_key": "bbox_size", "tag_value": "small"},
            {"id": "medium", "label": "medium", "tag_key": "bbox_size", "tag_value": "medium"},
            {"id": "large", "label": "large", "tag_key": "bbox_size", "tag_value": "large"},
            {"id": "hd512", "label": "hd512", "tag_key": "bbox_size", "tag_value": "hd512"},
            {"id": "native256", "label": "native256 (repeated fixed window)", "tag_key": "bbox_size", "tag_value": "native256"},
        ],
    },
    "mixed-read-write": {
        "group": "Production Operational Workloads",
        "heading": "### Mixed Concurrent Read + Write",
        "first_column": "Operation",
        "scenarios": [
            {"id": "read", "label": "read", "tag_key": "query_type", "tag_value": "read"},
            {"id": "write", "label": "write", "tag_key": "query_type", "tag_value": "write"},
        ],
    },
    "rbac-rls": {
        "group": "Production Operational Workloads",
        "heading": "### Authenticated RBAC / RLS + Field Masking",
        "first_column": "Workload",
        "scenarios": [
            {"id": "rbac_rls", "label": "rbac_rls", "tag_key": "query_type", "tag_value": "rbac_rls"},
        ],
    },
}
REPORT_GROUPS = [
    ("Common Standards: Feature", ["attribute-filter", "spatial-bbox", "pagination", "concurrent"]),
    ("Common Standards: Raster", ["wms-getmap", "wms-reprojection"]),
    ("Secondary Standards", ["wfs-getfeature", "wfs-filtered", "wms-getfeatureinfo", "wms-filtered", "wmts", "wcs"]),
    ("Modern Transfer & Raster", ["mvt-tiles", "cog-export"]),
    ("Supplemental Native Protocols", ["geoservices-query", "geoservices-pbf", "geoservices-query-diagnostics", "geoservices-export", "geoservices-identify"]),
    ("Production Operational Workloads", ["mixed-read-write", "rbac-rls"]),
]
SERVER_LABELS = {
    "honua": "Honua Server",
    "geoserver": "GeoServer",
    "qgis": "QGIS Server",
}


def parse_result_filename(filename):
    """Parse server, test, and run id from a result filename."""
    stem = Path(filename).stem

    for server in SERVERS:
        prefix = server + "-"
        if not stem.startswith(prefix):
            continue

        remainder = stem[len(prefix) :]
        for test in sorted(TEST_DEFINITIONS.keys(), key=len, reverse=True):
            if remainder == test:
                return server, test, "default"

            test_prefix = test + "-"
            if remainder.startswith(test_prefix):
                return server, test, remainder[len(test_prefix) :]

    return None


def duration_seconds(value, default=None):
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip().lower()
    if not text:
        return default

    try:
        if text.endswith("ms"):
            return float(text[:-2]) / 1000.0
        if text.endswith("s"):
            return float(text[:-1])
        if text.endswith("m"):
            return float(text[:-1]) * 60.0
        if text.endswith("h"):
            return float(text[:-1]) * 3600.0
        return float(text)
    except ValueError:
        return default


def scenario_duration_for_test(run_metadata, test):
    tests = run_metadata.get("tests", {}) if isinstance(run_metadata, dict) else {}
    entry = tests.get(test, {}) if isinstance(tests.get(test), dict) else {}
    seconds = duration_seconds(entry.get("scenario_duration_seconds"))
    return seconds if seconds and seconds > 0 else None


def compute_metrics(values, scenario_duration_seconds=None):
    """Compute benchmark metrics from a list of duration values (ms)."""
    if not values:
        return None

    values_sorted = sorted(values)
    n = len(values_sorted)
    rps_denominator = scenario_duration_seconds or 120.0

    return {
        "rps": round_metric(n / rps_denominator),
        "p50": round_metric(values_sorted[min(int(n * 0.50), n - 1)]),
        "p95": round_metric(values_sorted[min(int(n * 0.95), n - 1)]),
        "p99": round_metric(values_sorted[min(int(n * 0.99), n - 1)]),
    }


def metrics_from_summary(duration_metric, request_metric, scenario_duration_seconds=None, error_metric=None):
    if not duration_metric or not request_metric:
        return None

    request_count = request_metric.get("count")
    if request_count is not None and float(request_count) <= 0:
        return None

    if scenario_duration_seconds:
        rps = (float(request_count) / scenario_duration_seconds) if request_count is not None else None
    else:
        rps = request_metric.get("rate")

    parsed = {
        "rps": round_metric(rps),
        "p50": round_metric(duration_metric.get("med")),
        "p95": round_metric(duration_metric.get("p(95)")),
        "p99": round_metric(duration_metric.get("p(99)")),
    }
    error_rate = rate_value(error_metric)
    if error_rate is not None:
        parsed["error_rate_pct"] = round_metric(error_rate * 100)
    return parsed


def successful_metrics(metrics, tags, seconds):
    """Score one classified row on its successful requests. Return None if the row is absent."""
    suffix = next((name.removeprefix("explicit_errors") for name in metrics
                   if parse_metric_name(name) == ("explicit_errors", tags)), None)
    requests = metric_for_tags(metrics, "http_reqs", tags)
    if suffix is None or not requests or not requests.get("count"):
        return None
    counts = measured_error_counts(metrics, suffix)
    succeeded = scored_successes(metrics, suffix)
    rate = requests["rate"] * succeeded / requests["count"] if requests.get("rate") is not None else None
    latency = metric_for_tags(metrics, "successful_duration", tags)
    parsed = metrics_from_summary(latency, {"count": succeeded, "rate": rate}, seconds) or {}
    row = {**parsed, "error_rate_pct": round(100 * counts["rate"], 4), "explicit_errors": counts}
    if (share := rate_value(metric_for_tags(metrics, "empty_answers", tags))) is not None:
        row[SHARE] = share
    if not parsed:
        return row
    score = {**{name: parsed[name] for name in BOUNDED_METRICS}, "scored_requests": succeeded, "measured_seconds": seconds,
             "mean_ms": latency.get("avg"), "longest_ms": longest_request(metrics, client_pool_suffix(metrics, tags))}
    return {**row, "score": score, **charged_errors(row, score, metrics, tags)}


def charged_errors(row, score, metrics, tags):
    """Bound a row by every error of its clients. A cheap error in one workload of a level leaves time for the others."""
    pool_counts = measured_error_counts(metrics, client_pool_suffix(metrics, tags))
    bound = run_bound(score, row["explicit_errors"], pool_counts)
    return {**({"level_errors": pool_counts} if "workload" in tags else {}), **({"error_bound": bound} if bound else {})}


def parse_metric_name(metric_name):
    if "{" not in metric_name or not metric_name.endswith("}"):
        return metric_name, {}

    base, raw_tags = metric_name.split("{", 1)
    tags = {}
    for part in raw_tags[:-1].split(","):
        if not part or ":" not in part:
            continue
        key, value = part.split(":", 1)
        tags[key] = value
    return base, tags


def metric_for_tags(metrics, metric_name, expected_tags):
    expected = {str(key): str(value) for key, value in expected_tags.items()}
    for key, value in metrics.items():
        base, tags = parse_metric_name(key)
        if base == metric_name and tags == expected:
            return value
    return None


RASTER_METRICS = {
    "waiting_p95_ms": "waiting / TTFB p95 ms",
    "receiving_p95_ms": "receiving p95 ms",
    "body_bytes_per_request": "response body bytes/req",
    "output_pixels_per_request": "output pixels/req",
    "output_mpix_per_second": "output Mpix/s",
    "body_bytes_per_second": "delivered body bytes/s",
}
RASTER_POINTS = {"http_req_waiting", "http_req_receiving", "raster_response_body_bytes", "raster_output_pixels",
                 "raster_drain", "raster_drain_errors", "raster_drain_body_bytes", "raster_drain_pixels"}


def valid_raster_value(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def raster_metrics(count, seconds, waiting, receiving, body_bytes, pixels):
    values = {"waiting_p95_ms": waiting, "receiving_p95_ms": receiving}
    if valid_raster_value(count) and count > 0:
        if valid_raster_value(body_bytes):
            values["body_bytes_per_request"] = body_bytes / count
            if valid_raster_value(seconds) and seconds > 0:
                values["body_bytes_per_second"] = body_bytes / seconds
        if valid_raster_value(pixels):
            values["output_pixels_per_request"] = pixels / count
            if valid_raster_value(seconds) and seconds > 0:
                values["output_mpix_per_second"] = pixels / seconds / 1_000_000
    return {key: value for key, value in values.items() if valid_raster_value(value)}


def raster_window_metrics(counts, seconds, waiting, receiving, separate_drain):
    if separate_drain is None:
        separate_drain = "drained_requests" in counts
    window = window_counts(counts, separate_drain=separate_drain)
    delivered = window["requests"] - (window.get("errors") or 0)
    metrics = raster_metrics(delivered, seconds, waiting, receiving,
                             window["delivered_body_bytes"], window["delivered_pixels"])
    if separate_drain:
        metrics["rps"] = round_metric(delivered / seconds) if seconds else None
    return metrics


def raster_point_metrics(series, count, seconds, separate_drain=None):
    def p95(name):
        values = sorted(series.get(name, []))
        if len(values) != count:
            return None
        # k6 Trend percentiles interpolate adjacent observations.
        index = (count - 1) * 0.95
        lower = int(index)
        return values[lower] + (values[min(lower + 1, count - 1)] - values[lower]) * (index - lower)

    def total(name):
        samples = series.get(name, [])
        if len(samples) != count or any(int(value) != value for value in samples):
            return None
        if name in ("raster_drain", "raster_drain_errors") and any(value not in (0, 1) for value in samples):
            return None
        return int(sum(samples))

    counts = {"requests": count, "delivered_body_bytes": total("raster_response_body_bytes"),
              "delivered_pixels": total("raster_output_pixels")}
    if any(name.startswith("raster_drain") for name in series):
        # Point streams are parsed only after all checks, including drain, pass.
        counts.update(errors=0, http_failures=0, drained_requests=total("raster_drain"),
                      drained_errors=total("raster_drain_errors"), drained_body_bytes=total("raster_drain_body_bytes"),
                      drained_pixels=total("raster_drain_pixels"))
    return raster_window_metrics(counts, seconds, p95("http_req_waiting"), p95("http_req_receiving"), separate_drain)


def parse_k6_point_stream(filepath, run_metadata=None):
    """Parse a k6 point-stream JSON file into scenario metrics."""
    test = None
    parsed_name = parse_result_filename(Path(filepath).name)
    if parsed_name:
        _, test, _ = parsed_name

    definitions = TEST_DEFINITIONS.get(test, {}).get("scenarios", [])
    scenario_duration_seconds = scenario_duration_for_test(run_metadata or {}, test)
    points = defaultdict(list)
    raster_points = defaultdict(lambda: defaultdict(list))

    with open(filepath) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue

            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            name = entry.get("metric")
            if entry.get("type") != "Point" or (
                name != "http_req_duration" and (test not in RASTER_TRACKS or name not in RASTER_POINTS)
            ):
                continue

            data = entry.get("data", {})
            tags = data.get("tags", {})
            if tags.get("phase") == "warmup":
                continue

            scenario = None
            for definition in definitions:
                if tags.get(definition["tag_key"]) == definition["tag_value"]:
                    scenario = definition["id"]
                    break
            if test in RASTER_TRACKS and scenario is None:
                continue
            if scenario is None:
                scenario = (
                    tags.get("query_type")
                    or tags.get("bbox_size")
                    or tags.get("concurrency")
                    or "mixed"
                )
            if name in RASTER_POINTS:
                if valid_raster_value(data.get("value")):
                    raster_points[scenario][name].append(data["value"])
                continue
            points[scenario].append(data.get("value", 0))

            if test == "concurrent" and tags.get("concurrency") and tags.get("workload"):
                points[
                    f"{CONCURRENT_WORKLOAD_PREFIX}{tags['concurrency']}:{tags['workload']}"
                ].append(data.get("value", 0))

    parsed = {}
    for scenario, values in points.items():
        metrics = compute_metrics(values, scenario_duration_seconds)
        if metrics:
            if test in RASTER_TRACKS:
                separate = (run_metadata or {}).get("tests", {}).get(test, {}).get("separate_drain")
                metrics.update(raster_point_metrics(raster_points[scenario], len(values), scenario_duration_seconds, separate))
            parsed[scenario] = metrics
    return parsed


def measured_overall_from_summary(metrics):
    """Marginal summaries cannot establish a nonduplicated combined distribution.

    In particular, concurrency and workload tags overlap. Never sum their rates
    or average percentiles. Only per-scenario rows are available from summaries.
    """
    return


def raster_summary_metrics(metrics, tags, requests, duration_seconds, separate_drain=None):
    def field(name, key):
        return (metric_for_tags(metrics, name, tags) or {}).get(key)

    counts = raster_delivery_counts(metrics, tags, requests)
    return raster_window_metrics(counts, duration_seconds, field("http_req_waiting", "p(95)"),
                                 field("http_req_receiving", "p(95)"), separate_drain)


def raster_counter(metrics, tags, name, field="count"):
    metric = metric_for_tags(metrics, name, tags)
    value = metric.get(field) if isinstance(metric, dict) else None
    return value if type(value) is int and value >= 0 else None


def raster_true_count(metrics, tags, name, requests):
    # k6 Rate "passes" counts true samples, including failures or late completions.
    yes = raster_counter(metrics, tags, name, "passes")
    no = raster_counter(metrics, tags, name, "fails")
    return yes if yes is not None and no is not None and yes + no == requests else None


def raster_delivery_counts(metrics, tags, requests):
    counts = {
        "requests": requests,
        "errors": raster_true_count(metrics, tags, "errors", requests),
        "http_failures": raster_true_count(metrics, tags, "http_req_failed", requests),
        "delivered_body_bytes": raster_counter(metrics, tags, "raster_response_body_bytes"),
        "delivered_pixels": raster_counter(metrics, tags, "raster_output_pixels"),
    }
    if any(name.startswith("raster_drain") for name in metrics):
        counts.update(
            drained_requests=raster_true_count(metrics, tags, "raster_drain", requests),
            drained_errors=raster_counter(metrics, tags, "raster_drain_errors"),
            drained_body_bytes=raster_counter(metrics, tags, "raster_drain_body_bytes"),
            drained_pixels=raster_counter(metrics, tags, "raster_drain_pixels"),
        )
    return counts


def raster_delivery_rows(path, test):
    """Read measured k6 summary counters even when a failed run cannot be ranked."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    metrics = data.get("metrics") if isinstance(data, dict) else None
    if not isinstance(metrics, dict):
        return []

    rows = []
    for definition in TEST_DEFINITIONS[test]["scenarios"]:
        tags = {definition["tag_key"]: definition["tag_value"]}
        requests = raster_counter(metrics, tags, "http_reqs")
        if requests is None:
            continue
        rows.append({
            "run": path.name, "scenario": definition["id"],
            **raster_delivery_counts(metrics, tags, requests),
        })
    return rows


def parse_k6_summary(data, test, run_metadata=None):
    """Parse a k6 summary-export JSON object into scenario and overall metrics."""
    metrics = data.get("metrics", {})
    if validation_failures(data):
        return {}, None
    definitions = TEST_DEFINITIONS.get(test, {}).get("scenarios", [])
    scenario_duration_seconds = scenario_duration_for_test(run_metadata or {}, test)

    by_scenario = {}
    for definition in definitions:
        scenario_id = definition["id"]
        tag_key = definition["tag_key"]
        tag_value = definition["tag_value"]
        duration_metric = metric_for_tags(metrics, "http_req_duration", {tag_key: tag_value})
        request_metric = metric_for_tags(metrics, "http_reqs", {tag_key: tag_value})
        error_metric = (
            metric_for_tags(metrics, "errors", {tag_key: tag_value})
            or metric_for_tags(metrics, "http_req_failed", {tag_key: tag_value})
            or metrics.get("errors")  # Validated zero globally, therefore zero per scenario.
        )
        parsed = successful_metrics(metrics, {tag_key: str(tag_value)}, scenario_duration_seconds) if (
            classifies_errors(metrics)) else metrics_from_summary(
            duration_metric,
            request_metric,
            scenario_duration_seconds,
            error_metric,
        )
        if parsed:
            if test in RASTER_TRACKS:
                parsed.update(raster_summary_metrics(
                    metrics, {tag_key: tag_value}, request_metric.get("count"), scenario_duration_seconds,
                    (run_metadata or {}).get("tests", {}).get(test, {}).get("separate_drain"),
                ))
            by_scenario[scenario_id] = parsed

    if test == "concurrent":
        for concurrency in CONCURRENT_LEVELS:
            for workload_id, _label, _weight in CONCURRENT_WORKLOADS:
                tags = {"concurrency": concurrency, "workload": workload_id}
                duration_metric = metric_for_tags(metrics, "http_req_duration", tags)
                request_metric = metric_for_tags(metrics, "http_reqs", tags)
                error_metric = (
                    metric_for_tags(metrics, "errors", tags)
                    or metric_for_tags(metrics, "http_req_failed", tags)
                    or metrics.get("errors")
                )
                parsed = successful_metrics(metrics, tags, scenario_duration_seconds) if (
                    classifies_errors(metrics)) else metrics_from_summary(
                    duration_metric,
                    request_metric,
                    scenario_duration_seconds,
                    error_metric,
                )
                if parsed:
                    by_scenario[
                        f"{CONCURRENT_WORKLOAD_PREFIX}{concurrency}:{workload_id}"
                    ] = parsed

    # Overall must reflect only the measured phase. The global untagged
    # http_req_duration / http_reqs / errors metrics aggregate warmup +
    # measured traffic, so aggregate the measured (non-warmup) tagged
    # sub-metrics instead.
    overall = measured_overall_from_summary(metrics)

    return by_scenario, overall


def parse_result_file(filepath, test, run_metadata=None):
    """Parse either summary JSON or point-stream JSON results."""
    if integrity_failures(filepath, allow_point_stream=True):
        return {}, None
    try:
        with open(filepath) as f:
            data = json.load(f)
    except json.JSONDecodeError:
        return parse_k6_point_stream(filepath, run_metadata), None

    if isinstance(data, dict) and "metrics" in data:
        return parse_k6_summary(data, test, run_metadata)

    return {}, None


def aggregate_errors(runs):
    """Total the explicit errors of a row over its runs and take the median of its bounded scores."""
    found = {}
    if counts := values_by_run(runs):
        found.update(explicit_errors=combine_counts(counts.values()), explicit_errors_by_run=counts)
        found["error_rate_pct"] = round(100 * found["explicit_errors"]["rate"], 4)
    if level := values_by_run(runs, "level_errors"):
        found.update(level_errors=combine_counts(level.values()), level_errors_by_run=level)
    if scores := values_by_run(runs, "score"):
        found["score_by_run"] = scores
        bounds = [runs[run].get("error_bound") for run in scores]
        if bound := median_bound(list(scores.values()), bounds):
            found["error_bound"] = bound
    return found


def aggregate_runs(raw):
    aggregated = {}

    for server in raw:
        aggregated[server] = {}
        for test in raw[server]:
            aggregated[server][test] = {}
            for scenario in raw[server][test]:
                runs = raw[server][test][scenario]
                run_metrics = list(runs.values())
                scenario_metrics = {}

                for key in ("rps", "p50", "p95", "p99", "error_rate_pct"):
                    values = [m[key] for m in run_metrics if m.get(key) is not None]
                    if values:
                        scenario_metrics[key] = round_metric(statistics.median(values))
                scenario_metrics.update(aggregate_errors(runs))
                shares = [m[SHARE] for m in run_metrics if SHARE in m]
                if shares and len(shares) == len(run_metrics):
                    scenario_metrics[SHARE] = max(shares)

                if test in RASTER_TRACKS:
                    for key in RASTER_METRICS:
                        values = [m[key] for m in run_metrics if m.get(key) is not None]
                        if values and len(values) == len(run_metrics):
                            scenario_metrics[key] = round(statistics.median(values), 3)

                if scenario_metrics:
                    aggregated[server][test][scenario] = scenario_metrics

    return aggregated


def collect_results(results_dir, run_metadata=None):
    """Return the results across all runs, the overall results and the cells over the error budget."""
    scenario_runs = defaultdict(
        lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    )
    overall_runs = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))

    for filepath in sorted(Path(results_dir).glob("*.json")):
        if filepath.name in ("report.json",):
            continue

        parsed_name = parse_result_filename(filepath.name)
        if not parsed_name:
            continue

        server, test, run_id = parsed_name
        scenario_metrics, overall_metrics = parse_result_file(filepath, test, run_metadata)

        for scenario, metrics in scenario_metrics.items():
            scenario_runs[server][test][scenario][run_id] = metrics

        if overall_metrics:
            overall_runs[server][test]["overall"][run_id] = overall_metrics

    failed_cells = take_failed_cells(scenario_runs)
    return aggregate_runs(scenario_runs), aggregate_runs(overall_runs), failed_cells


def collect_shape_audits(results_dir):
    audits = {}

    for filepath in sorted(Path(results_dir).glob("*-response-shapes.json")):
        try:
            with open(filepath) as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            print(f"WARNING: cannot read shape audit {filepath}: {exc}", file=sys.stderr)
            continue

        server = data.get("server")
        entries = data.get("entries")
        if server and isinstance(entries, list):
            audits[server] = audited_shape_entries(data, server)

    return audits


def format_value(value):
    return "—" if value is None else value


def format_table(headers, rows):
    lines = []
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
    for row in rows:
        lines.append("| " + " | ".join(str(format_value(c)) for c in row) + " |")
    return "\n".join(lines)


def add_scenario_section(lines, aggregated, servers, test, heading, first_column):
    lines.append(heading)
    lines.append("")
    headers = [first_column, "Metric"] + [SERVER_LABELS.get(s, s) for s in servers]
    rows = []

    for definition in TEST_DEFINITIONS[test]["scenarios"]:
        scenario = definition["id"]
        if scenario in {"native256", "source16", "source384"} and not any(
            scenario in aggregated.get(server, {}).get(test, {}) for server in servers
        ):
            continue
        labels = [
            ("rps", "req/s"),
            ("p50", "p50 ms"),
            ("p95", "p95 ms"),
            ("p99", "p99 ms"),
            ("error_rate_pct", "error %"),
        ]
        if test in RASTER_TRACKS:
            labels.extend((key, label) for key, label in RASTER_METRICS.items()
                          if any(key in aggregated.get(s, {}).get(test, {}).get(scenario, {}) for s in servers))
        for metric, metric_label in labels:
            cells = {server: aggregated.get(server, {}).get(test, {}).get(scenario, {}) for server in servers}
            rows.append([definition["label"] if metric == "rps" else "", metric_label, *metric_cells(cells, metric)])

    lines.append(format_table(headers, rows))
    lines.append("")


def with_failed_cells(aggregated, failed_cells):
    """Return the scored rows with each failed cell in its place, for display only."""
    shown = {server: {test: dict(rows) for test, rows in tests.items()} for server, tests in aggregated.items()}
    for cell in failed_cells:
        shown.setdefault(cell["server"], {}).setdefault(cell["test"], {})[cell["scenario"]] = cell
    return shown


def has_concurrent_workload_data(aggregated, servers):
    for server in servers:
        scenarios = aggregated.get(server, {}).get("concurrent", {})
        if any(key.startswith(CONCURRENT_WORKLOAD_PREFIX) for key in scenarios):
            return True
    return False


def format_mix_weight(value):
    if value is None:
        return "-"
    return f"{float(value) * 100:.0f}%"


def concurrent_metadata(run_metadata):
    tests = run_metadata.get("tests", {}) if isinstance(run_metadata, dict) else {}
    entry = tests.get("concurrent", {}) if isinstance(tests.get("concurrent"), dict) else {}
    levels = entry.get("concurrent_levels") or list(CONCURRENT_LEVELS)
    workloads = entry.get("concurrent_workloads") or [workload[0] for workload in CONCURRENT_WORKLOADS]
    mix = entry.get("concurrent_mix")
    if not isinstance(mix, dict):
        mix = DEFAULT_CONCURRENT_MIX
    profile = entry.get("concurrent_workload_profile") or "canonical_mixed"
    return levels, workloads, mix, profile


def add_concurrent_workload_section(lines, aggregated, servers, run_metadata):
    if not has_concurrent_workload_data(aggregated, servers):
        return

    levels, workloads, mix, profile = concurrent_metadata(run_metadata)

    lines.append("#### Concurrent Workload Breakdown")
    lines.append("")
    if profile == "focused":
        selected = ", ".join(workloads)
        lines.append(f"Focused concurrent diagnostic workload: {selected}.")
    else:
        mix_text = ", ".join(
            f"{format_mix_weight(mix.get(workload_id))} {CONCURRENT_WORKLOAD_LABELS.get(workload_id, workload_id)}"
            for workload_id in workloads
        )
        lines.append(f"Canonical mixed workload: {mix_text}.")
    lines.append("Rows are reported when k6 exports both `concurrency` and `workload` tags.")
    lines.append("")

    headers = ["VUs", "Workload", "Mix", "Metric"] + [
        SERVER_LABELS.get(s, s) for s in servers
    ]
    rows = []
    for concurrency in levels:
        for workload_id in workloads:
            workload_label = CONCURRENT_WORKLOAD_LABELS.get(workload_id, workload_id)
            workload_weight = format_mix_weight(mix.get(workload_id))
            scenario = f"{CONCURRENT_WORKLOAD_PREFIX}{concurrency}:{workload_id}"
            if not any(
                aggregated.get(server, {}).get("concurrent", {}).get(scenario)
                for server in servers
            ):
                continue

            for metric, metric_label in [
                ("rps", "req/s"),
                ("p50", "p50 ms"),
                ("p95", "p95 ms"),
                ("p99", "p99 ms"),
                ("error_rate_pct", "error %"),
            ]:
                row = [
                    concurrency if metric == "rps" else "",
                    workload_label if metric == "rps" else "",
                    workload_weight if metric == "rps" else "",
                    metric_label,
                ]
                cells = {server: aggregated.get(server, {}).get("concurrent", {}).get(scenario, {}) for server in servers}
                rows.append([*row, *metric_cells(cells, metric)])

    if rows:
        lines.append(format_table(headers, rows))
        lines.append("")


def add_overall_section(lines, aggregated_overall, servers, test, heading):
    lines.append(heading)
    lines.append("")
    lines.append("Per-scenario breakdown is unavailable in these summary exports.")
    lines.append("")

    headers = ["Metric"] + [SERVER_LABELS.get(s, s) for s in servers]
    rows = []
    for metric, label in [
        ("rps", "req/s"),
        ("p50", "p50 ms"),
        ("p95", "p95 ms"),
        ("p99", "p99 ms"),
        ("error_rate_pct", "error %"),
    ]:
        row = [label]
        for server in servers:
            row.append(
                aggregated_overall.get(server, {})
                .get(test, {})
                .get("overall", {})
                .get(metric)
            )
        rows.append(row)

    lines.append(format_table(headers, rows))
    lines.append("")


def add_shape_audit_section(lines, shape_audits, servers):
    if not shape_audits:
        return

    feature_rows = []
    raster_rows = []

    for server in servers:
        for entry in shape_audits.get(server, []):
            row = [
                SERVER_LABELS.get(server, server),
                f"{entry.get('protocol')} / {entry.get('suite')} / {entry.get('request')}",
                entry.get("status"),
                entry.get("content_type"),
                entry.get("bytes"),
                str(entry.get("sha256", ""))[:16] + "…",
                entry.get("summary"),
            ]
            if entry.get("family") == "raster":
                raster_rows.append(row)
            else:
                feature_rows.append(row)

    if not feature_rows and not raster_rows:
        return

    lines.append("## Response Shape Audit")
    lines.append("")

    if feature_rows:
        lines.append("### Feature Shapes")
        lines.append("")
        lines.append(
            format_table(
                ["Server", "Request", "Status", "Content-Type", "Bytes", "SHA256", "Shape"],
                feature_rows,
            )
        )
        lines.append("")

    if raster_rows:
        lines.append("### Raster Shapes")
        lines.append("")
        lines.append(
            format_table(
                ["Server", "Request", "Status", "Content-Type", "Bytes", "SHA256", "Shape"],
                raster_rows,
            )
        )
        lines.append("")


def comparable_shape_value(entry, key):
    value = entry.get(key)
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, dict):
        return tuple(sorted(value.items()))
    return value


def compare_shape_group(entries):
    if len(entries) < 2:
        if entries and entries[0].get("suite") in ("wcs", "cog-export"):
            if entries[0].get("status") != 200:
                return "Blocked", "Raster sample did not return HTTP 200"
            verdict, note = compare_raster_evidence(entries)
            if verdict != "Comparable":
                return verdict, note
        return "Single-server row", "No cross-server comparability claim"

    statuses = {entry.get("status") for entry in entries}
    if statuses != {200}:
        return "Blocked", "One or more servers did not return HTTP 200"

    family = entries[0].get("family")
    if family == "feature":
        core_keys = [
            "point_records_sha256",
            "feature_count",
            "first_feature_geometry_type",
            "first_feature_property_keys",
            "first_feature_property_types",
        ]
        metadata_only = []
        for key in core_keys:
            values = {comparable_shape_value(entry, key) for entry in entries}
            if len(values) > 1:
                return "Not comparable", f"Core payload drift in {key}"

        id_kind_values = {comparable_shape_value(entry, "first_feature_id_kind") for entry in entries}
        if len(id_kind_values) > 1:
            metadata_only.append("feature id representation differs")

        meta_values = {comparable_shape_value(entry, "metadata_flags") for entry in entries}
        top_key_values = {comparable_shape_value(entry, "top_level_keys") for entry in entries}
        if len(meta_values) > 1 or len(top_key_values) > 1:
            metadata_only.append("top-level metadata differs")

        aliases = {tuple(entry.get("verified_identity_aliases", [])) for entry in entries}
        if len(aliases) > 1:
            metadata_only.append("verified identity aliases differ")

        if metadata_only:
            return "Comparable with metadata drift", "; ".join(metadata_only)

        return "Comparable", "Core payload shape matches"

    return compare_raster_evidence(entries)


def add_payload_comparability_section(lines, shape_audits, servers):
    groups = defaultdict(list)
    for server in servers:
        for entry in shape_audits.get(server, []):
            groups[(entry.get("family"), entry.get("suite"), entry.get("request"))].append(
                {
                    "server": server,
                    "entry": entry,
                }
            )

    if not groups:
        return

    lines.append("## Payload Comparability")
    lines.append("")
    rows = []
    for (_, suite, request), grouped in sorted(groups.items(), key=lambda item: (item[0][1], item[0][2])):
        ordered = sorted(grouped, key=lambda item: SERVERS.index(item["server"]) if item["server"] in SERVERS else 999)
        verdict, note = compare_shape_group([item["entry"] for item in ordered])
        rows.append(
            [
                f"{suite} / {request}",
                ", ".join(SERVER_LABELS.get(item["server"], item["server"]) for item in ordered),
                verdict,
                note,
            ]
        )

    lines.append(format_table(["Request", "Servers", "Verdict", "Notes"], rows))
    lines.append("")


def add_audit_findings_section(lines, shape_audits, servers):
    findings = []
    grouped = defaultdict(list)

    for server in servers:
        for entry in shape_audits.get(server, []):
            grouped[(server, entry.get("family"), entry.get("suite"))].append(entry)

    for (server, family, suite), entries in sorted(grouped.items(), key=lambda item: item[0]):
        request_names = {entry.get("request") for entry in entries if entry.get("request")}
        hashes = {entry.get("sha256") for entry in entries if entry.get("sha256")}

        if family == "raster" and len(request_names) > 1 and len(hashes) == 1:
            findings.append(
                [
                    SERVER_LABELS.get(server, server),
                    suite,
                    "Scenario collapse",
                    "All sampled variants returned the same raster hash",
                ]
            )

        if family == "feature":
            empty_requests = sorted(
                entry.get("request")
                for entry in entries
                if entry.get("feature_count") == 0 and entry.get("request")
            )
            if empty_requests:
                findings.append(
                    [
                        SERVER_LABELS.get(server, server),
                        suite,
                        "Empty sample",
                        "No features/results in sampled request(s): " + ", ".join(empty_requests),
                    ]
                )

    if not findings:
        return

    lines.append("## Audit Findings")
    lines.append("")
    lines.append(format_table(["Server", "Suite", "Finding", "Notes"], findings))
    lines.append("")


def add_benchmark_semantics_section(lines, run_metadata):
    tests = run_metadata.get("tests", {}) if isinstance(run_metadata, dict) else {}
    observed_tests = set(tests)
    if not observed_tests:
        return

    measurement_policy = (
        run_metadata.get("measurement_policy", {})
        if isinstance(run_metadata.get("measurement_policy"), dict)
        else {}
    )
    rows = []

    if "spatial-bbox" in observed_tests:
        tolerance = run_metadata.get("bbox_tolerance_deg")
        note = "viewport/windowing bbox; not an exact spatial predicate row"
        if tolerance is not None:
            note += f"; edge tolerance={tolerance} degrees"
        rows.append(["`spatial-bbox`", note])

    if "attribute-filter" in observed_tests:
        rows.append(
            [
                "`attribute-filter`",
                "equality, numeric range, and literal-prefix LIKE filters via CQL2 where supported",
            ]
        )

    if "concurrent" in observed_tests:
        levels, workloads, mix, profile = concurrent_metadata(run_metadata)
        if profile == "focused":
            concurrent_note = (
                "focused concurrent diagnostic; selected levels="
                + ",".join(levels)
                + "; selected workloads="
                + ",".join(workloads)
            )
        else:
            mix_text = ", ".join(
                f"{format_mix_weight(mix.get(workload_id))} {CONCURRENT_WORKLOAD_LABELS.get(workload_id, workload_id)}"
                for workload_id in workloads
            )
            concurrent_note = (
                f"mixed workload: {mix_text}; report includes workload-tagged tail latency when available"
            )
        rows.append(
            [
                "`concurrent`",
                concurrent_note,
            ]
        )

    if observed_tests & SPATIAL_CACHE_SENSITIVE_TESTS:
        spatial_cache_default = measurement_policy.get(
            "spatial_response_caching_default",
            False,
        )
        rows.append(
            [
                "Spatial response caching",
                f"default={str(spatial_cache_default).lower()}; cache-assisted spatial/render rows must be run as a separate track",
            ]
        )

    response_body_policy = measurement_policy.get(
        "response_body_policy",
        "k6 discards default bodies, while measured feature requests use responseType=text so validators can inspect payloads",
    )
    rows.append(["Response validation", response_body_policy])

    if run_metadata.get("server_tuning"):
        rows.append(
            [
                "Pool profile",
                "connection/admission settings are reported as benchmark inputs, not hidden tuning",
            ]
        )

    if not rows:
        return

    lines.append("## Benchmark Semantics")
    lines.append("")
    lines.append(format_table(["Topic", "Policy"], rows))
    lines.append("")


def missing_runs(results_dir, run_metadata, servers, runs):
    """Return the reason for each scheduled run without a result, and for each unknown track."""
    missing = {}
    # Old receipts did not record this flag. Require GSR evidence when unknown;
    # only an explicitly disabled profile may skip the GeoServer GSR tracks.
    geoserver_gsr = run_metadata.get("server_tuning", {}).get("geoserver", {}).get("gsr_enabled", True)
    measured = measured_unsupported(results_dir, run_metadata)
    for server in servers:
        for test in run_metadata.get("tests", {}):
            try:
                supported = supports_test(server, test, geoserver_gsr)
            except ValueError as exc:
                missing[f"{server}-{test}"] = [str(exc)]
                continue
            if not supported or test in measured.get(server, {}):
                continue
            for run in range(1, runs + 1):
                name = f"{server}-{test}-run{run}.json"
                if not (Path(results_dir) / name).exists():
                    missing[name] = ["missing expected run"]
    return missing


def add_measurement_tables(lines, shown, overall, report_metadata):
    """Add the tables of every group. shown holds the scored rows with each failed cell in its place."""
    servers = report_metadata["servers"]
    for group_name, tests in REPORT_GROUPS:
        rendered_group = False
        for test in tests:
            has_scenario_data = any(
                shown.get(server, {}).get(test) for server in servers
            )
            has_overall_data = any(
                overall.get(server, {}).get(test) for server in servers
            )

            if not has_scenario_data and not has_overall_data:
                continue

            if not rendered_group:
                lines.append(f"## {group_name}")
                lines.append("")
                rendered_group = True

            heading = TEST_DEFINITIONS[test]["heading"]
            first_column = TEST_DEFINITIONS[test]["first_column"]
            if has_scenario_data:
                add_scenario_section(lines, shown, servers, test, heading, first_column)
                if test == "concurrent":
                    add_concurrent_workload_section(lines, shown, servers, report_metadata)
            else:
                add_overall_section(lines, overall, servers, test, heading)


def add_raster_delivery_section(lines, raster_delivery):
    if not raster_delivery:
        return
    lines.extend(["## Raster delivery by run", ""])
    lines.append(
        "Measured requests only. Errors count failed raster checks, including HTTP failures. "
        "Delivered bytes and pixels count responses that passed the in-load format and dimension checks. "
        "The payload audit separately checks the source and decoded samples."
    )
    lines.append("")
    lines.append(format_table(
        ["Run", "Scenario", "Requests", "Errors", "HTTP failures", "Delivered bytes", "Delivered pixels"],
        [[row[key] for key in ("run", "scenario", "requests", "errors", "http_failures",
                               "delivered_body_bytes", "delivered_pixels")] for row in raster_delivery],
    ))
    lines.append("")
    drained = [row for row in raster_delivery if "drained_requests" in row]
    if drained:
        lines.append("Delivery totals, latency and checks include responses completed at or after the cutoff. "
                     "Rates exclude the drain counts shown below.")
        lines.append("")
        lines.append(format_table(
            ["Run", "Scenario", "Drain requests", "Drain errors", "Drain bytes", "Drain pixels"],
            [[row[key] for key in ("run", "scenario", *DRAIN_COUNTS)] for row in drained],
        ))
        lines.append("")


def scheduled_results(results_dir, selected_servers):
    """Yield the path and track of every k6 result of the selected servers."""
    for path in sorted(Path(results_dir).glob("*-run[0-9]*.json")):
        parsed_name = parse_result_filename(path.name)
        if parsed_name and not (selected_servers and parsed_name[0] not in selected_servers):
            yield path, parsed_name[1]


def reported_servers(run_metadata, observed, selected_servers):
    """Return the servers of a report in display order."""
    discovered = observed | set(selected_servers or run_metadata.get("servers", []))
    if selected_servers:
        return [server for server in selected_servers if server in discovered]
    known = [server for server in SERVERS if server in discovered]
    return known + sorted(discovered - set(known))


def verified_metadata(results_dir, run_metadata, aggregated):
    """Return what the receipts of a run prove about its configuration, and what contradicts the declared one."""
    found = {}
    if measured := measured_unsupported(results_dir, run_metadata):
        found[REPORT_KEY] = measured
    if "honua" not in aggregated:
        return found, None
    reuse = table_total_evidence.verify(results_dir, run_metadata)
    found["verified_table_total_reuse"] = reuse
    problem = table_total_evidence.contradiction(reuse, run_metadata)
    if not problem and PAGE_TRACKS.intersection(run_metadata.get("tests", {})) and (gap := omitted_totals(reuse)):
        found["diagnostic_configuration"] = {"name": OMITTED_TOTALS, "reason": gap}
    return found, problem


def reported_cache_tiers(metadata, aggregated):
    """Return the cache tier of each track, which a limit on Honua's leads replaces."""
    return {test: ((honua_lead_limit(metadata, test) if "honua" in aggregated else None) or [entry.get("cache_tier")])[0]
            for test, entry in metadata.get("tests", {}).items()}


def derive_report(results_dir, runs, selected_servers=None):
    """Derive the content of report.json from the files of a run."""
    run_metadata = load_run_metadata(results_dir)
    aggregated, overall, failed_cells = collect_results(results_dir, run_metadata)
    shape_audits = collect_shape_audits(results_dir)
    paths = dict(scheduled_results(results_dir, selected_servers))
    observed = {*aggregated, *overall, *shape_audits, *(path.name.split("-", 1)[0] for path in paths)}
    servers = reported_servers(run_metadata, observed, selected_servers)
    if not servers:
        print("No results found in " + results_dir, file=sys.stderr)
        sys.exit(1)
    invalid_runs = {path.name: reasons for path in paths if (reasons := integrity_failures(path, allow_point_stream=True))}
    if (Path(results_dir) / "benchmark-metadata.json").exists() and run_metadata.get("runs") != runs:
        invalid_runs["campaign-runs"] = [f"the report covers {runs} runs, but {run_metadata.get('runs')!r} were scheduled"]
    invalid_runs.update(missing_runs(results_dir, run_metadata, selected_servers or run_metadata.get("servers", []), runs))
    if not invalid_runs and not overall and not any(rows for tests in aggregated.values() for rows in tests.values()):
        invalid_runs["campaign"] = ["no valid measurements for supported server/test pairs"]
    verified, problem = verified_metadata(results_dir, run_metadata, aggregated)
    if problem:
        invalid_runs["honua-table-total-reuse"] = [problem]
    # Kept apart from the declarations in "tests", which must match the run metadata.
    tiers = verified_tile_cache_tiers(results_dir, run_metadata, aggregated, runs)
    metadata = {**run_metadata, "servers": servers, "confirmed_tile_cache_tiers": tiers, **verified}
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "dataset": "small",
        "runs": runs,
        "valid": not invalid_runs,
        "invalid_runs": invalid_runs,
        "k6_exit_status": {path.name: exit_status(path) for path in paths},
        "superseded_runs": superseded_runs.read_record(results_dir),
        "failed_cells": failed_cells,
        "invalid_rows": invalid_rows(aggregated, failed_cells),
        "unsupported_cells": unsupported_cells(metadata),
        "raster_delivery": [row for path, track in paths.items() if track in RASTER_TRACKS
                            for row in raster_delivery_rows(path, track)],
        "run_metadata": metadata,
        "cache_tiers": reported_cache_tiers(metadata, aggregated),
        "results": {server: aggregated.get(server, {}) for server in servers},
        "overall_results": {server: overall.get(server, {}) for server in servers},
        "response_shape_audits": {server: shape_audits.get(server, []) for server in servers},
    }


def validity_lines(report):
    """State what keeps a report from being evidence, or from holding a win."""
    lines = []
    if report["invalid_runs"]:
        lines += ["**INVALID / INCOMPLETE EVIDENCE — failed runs are excluded from performance tables.**",
                  "Do not publish comparisons or promote a baseline from this campaign.", "",
                  *(f"- `{name}`: {'; '.join(reasons)}" for name, reasons in sorted(report["invalid_runs"].items())), ""]
    if configuration := report["run_metadata"].get("diagnostic_configuration"):
        lines += [(f"**DIAGNOSTIC CONFIGURATION `{configuration['name']}`** — {configuration['reason']}. "
                   "Honua leads and ties on page tracks are not wins."), ""]
    return lines


def render_report(report):
    """Render report.md from the content of report.json alone, so that a publication can render it again."""
    metadata, servers, audits = report["run_metadata"], report["run_metadata"]["servers"], report["response_shape_audits"]
    lines = ["# GeoBench Results", "",
             f"Generated: {datetime.fromisoformat(report['timestamp']).strftime('%Y-%m-%d %H:%M UTC')}",
             f"Dataset: Small (100K points) | Runs: {report['runs']} (median reported)", "",
             *validity_lines(report),
             *disclosure_lines(report["results"], report["failed_cells"]),
             *superseded_runs.report_lines(report["superseded_runs"]),
             *unmeasured_lines(metadata), *lookup_lines(report["results"], metadata)]
    add_benchmark_semantics_section(lines, metadata)
    add_measurement_tables(lines, with_failed_cells(report["results"], report["failed_cells"]), report["overall_results"], metadata)
    add_raster_delivery_section(lines, report["raster_delivery"])
    add_cache_tier_section(lines, metadata)
    add_server_images_section(lines, metadata, servers)
    add_server_tuning_section(lines, metadata, servers)
    add_payload_comparability_section(lines, audits, servers)
    add_audit_findings_section(lines, audits, servers)
    add_shape_audit_section(lines, audits, servers)
    return "\n".join(lines)


def generate_report(results_dir, output_path, runs, selected_servers=None):
    # The saved JSON is the only input of the Markdown.
    data = json.dumps(derive_report(results_dir, runs, selected_servers), indent=2)
    report = json.loads(data)
    Path(output_path).write_text(render_report(report))
    print(f"Report written to {output_path}", file=sys.stderr)
    json_path = Path(output_path).with_suffix(".json")
    json_path.write_text(data)
    print(f"JSON written to {json_path}", file=sys.stderr)
    summary_archive.write_archive(results_dir, report["k6_exit_status"])


def ordered_tests(test_entries):
    ordered = [test for test in TEST_DEFINITIONS if test in test_entries]
    ordered.extend(sorted(test for test in test_entries if test not in TEST_DEFINITIONS))
    return ordered


def humanize_cache_tier(cache_tier):
    return str(cache_tier or "unknown").replace("_", " ")


def load_run_metadata(results_dir):
    results_path = Path(results_dir)
    metadata_path = results_path / "benchmark-metadata.json"
    metadata = {}
    if metadata_path.exists():
        try:
            with open(metadata_path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                metadata = loaded
        except (OSError, json.JSONDecodeError):
            metadata = {}

    default_cache_tier = metadata.get("default_cache_tier", "baseline")
    raw_tests = metadata.get("tests") if isinstance(metadata.get("tests"), dict) else {}

    observed_tests = []
    for path in sorted(results_path.glob("*-run[0-9]*.json")):
        parsed = parse_result_filename(path.name)
        if not parsed:
            continue
        _server, test, _run = parsed
        if test not in observed_tests:
            observed_tests.append(test)

    normalized_tests = {}
    # Observations may add legacy tracks, but cannot erase configured tracks
    # that failed before producing their first result file.
    for test in ordered_tests(set(raw_tests) | set(observed_tests)):
        raw_entry = raw_tests.get(test) if isinstance(raw_tests.get(test), dict) else {}
        cache_tier = raw_entry.get("cache_tier") or (
            "native_tile_delivery" if test in ("wmts", "mvt-tiles") else default_cache_tier
        )
        entry = dict(raw_entry)
        entry["cache_tier"] = cache_tier
        wmts_cache_policy = raw_entry.get("wmts_cache_policy") or metadata.get("wmts_cache_policy")
        if test == "wmts" and wmts_cache_policy:
            entry["wmts_cache_policy"] = wmts_cache_policy
        normalized_tests[test] = entry

    metadata["default_cache_tier"] = default_cache_tier
    metadata["tests"] = normalized_tests
    return metadata


def verified_tile_cache_tiers(results_dir, run_metadata, aggregated, runs):
    """Keep a declared tile tier only if the sampled headers of every run support it."""
    verified = {}
    for test, entry in run_metadata.get("tests", {}).items():
        for server, tier in (entry.get("server_cache_tiers") or {}).items():
            levels = aggregated.get(server, {}).get(test)
            logs = [Path(results_dir) / f"{server}-{test}-run{run}.log" for run in range(1, runs + 1)]
            if levels and all(log_supports_tier(log, server, test, tier, levels) for log in logs):
                verified.setdefault(test, {})[server] = tier
    return verified


def add_cache_tier_section(lines, run_metadata):
    tests = run_metadata.get("tests", {}) if isinstance(run_metadata, dict) else {}
    if not tests:
        return

    lines.append("## Cache Tiers")
    lines.append("")
    lines.append(f"Default non-tile tier: `{run_metadata.get('default_cache_tier', 'baseline')}`")
    lines.append("")
    lines.append("| Test | Cache tier | Notes |")
    lines.append("| --- | --- | --- |")
    for test in ordered_tests(tests):
        entry = tests.get(test, {})
        notes = []
        if test == "wmts" and entry.get("wmts_cache_policy"):
            notes.append(f"wmts_cache_policy={entry['wmts_cache_policy']}")
        if assisted := "verified_table_total_reuse" in run_metadata and honua_lead_limit(run_metadata, test):
            notes.append(f"Honua `{assisted[0]}`, its leads are diagnostic only: {assisted[1]}")
        declared = entry.get("server_cache_tiers") or {}
        verified = run_metadata.get("confirmed_tile_cache_tiers", {}).get(test, {})
        if mismatch := cache_tier_mismatch(verified):
            notes.append(f"diagnostic only, {mismatch}")
        if unconfirmed := sorted(server for server, tier in verified.items() if tier == NO_HIT_OBSERVED):
            notes.append(f"no cache hit observed for {', '.join(unconfirmed)}, but no header confirms a render per request")
        if unknown := sorted(declared.keys() - verified.keys()):
            notes.append(f"cache tier unknown for {', '.join(unknown)}, sampled headers do not support the declaration")
        if test == "spatial-bbox" and run_metadata.get("bbox_tolerance_deg") is not None:
            notes.append(f"bbox_tolerance_deg={run_metadata['bbox_tolerance_deg']}")
        lines.append(
            f"| {test} | {humanize_cache_tier(entry.get('cache_tier'))} | {'; '.join(notes) or '-'} |"
        )
    lines.append("")


def add_server_tuning_section(lines, run_metadata, servers=None):
    tuning = run_metadata.get("server_tuning", {}) if isinstance(run_metadata, dict) else {}
    if not tuning:
        return

    lines.append("## Server Tuning")
    lines.append("")
    lines.append("| Server | Setting | Value |")
    lines.append("| --- | --- | --- |")
    for server in (servers or SERVERS):
        settings = tuning.get(server)
        if not isinstance(settings, dict):
            continue
        for key in sorted(settings):
            lines.append(f"| {SERVER_LABELS.get(server, server)} | `{key}` | `{settings[key]}` |")
    lines.append("")


def add_server_images_section(lines, run_metadata, servers=None):
    images = run_metadata.get("server_images", {}) if isinstance(run_metadata, dict) else {}
    if not images:
        return

    lines.append("## Server Images")
    lines.append("")
    lines.append("| Component | Image |")
    lines.append("| --- | --- |")
    for server in (servers or SERVERS):
        image = images.get(server)
        if image:
            lines.append(f"| {SERVER_LABELS.get(server, server)} | `{image}` |")
    for component in ("postgis", "k6"):
        image = images.get(component)
        if image:
            lines.append(f"| {component} | `{image}` |")
    lines.append("")


def main():
    parser = argparse.ArgumentParser(description="Generate GeoBench report")
    parser.add_argument("--results-dir", required=True, help="Directory with k6 JSON results")
    parser.add_argument("--output", required=True, help="Output markdown file")
    parser.add_argument("--runs", type=int, default=5, help="Number of runs (for labeling)")
    parser.add_argument("--servers", help="Comma- or space-separated server ids to include")
    args = parser.parse_args()
    selected_servers = None
    if args.servers:
        selected_servers = [
            part.strip()
            for chunk in args.servers.split()
            for part in chunk.split(",")
            if part.strip()
        ]
    generate_report(args.results_dir, args.output, args.runs, selected_servers)


if __name__ == "__main__":
    main()
