#!/usr/bin/env python3
"""Record what a standard run was asked to measure, before any server starts."""

import json
import os
import secrets
import sys
from pathlib import Path

from benchmark_config import CACHE_ASSISTED, REMEMBERED_TOTALS_REASON, tile_cache_tiers
from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE
from geoserver_logging import PROFILE as GEOSERVER_LOGGING_PROFILE
from honua_key_provider import uses_test_kms
from point_query_evidence import query_env
from table_total_evidence import page_offsets, requested_policies

DEFAULT_CONCURRENT_MIX = {"bbox": 0.40, "equality": 0.30, "range": 0.20, "like": 0.10}

# Duration, warmup, clients and scenarios: the variable that sets each one, and its default.
TEST_PROFILES = {
    "attribute-filter": ("ATTRIBUTE_FILTER_DURATION", "120s", "ATTRIBUTE_FILTER_WARMUP", "60s", "ATTRIBUTE_FILTER_VUS", "10", "ATTRIBUTE_FILTER_SCENARIOS", "equality,range,like"),
    "spatial-bbox": ("SPATIAL_BBOX_DURATION", "120s", "SPATIAL_BBOX_WARMUP", "60s", "SPATIAL_BBOX_VUS", "10", "SPATIAL_BBOX_SCENARIOS", "small,medium,large"),
    "concurrent": ("CONCURRENT_DURATION", "120s", "CONCURRENT_WARMUP", "60s", None, None, None, None),
    "pagination": ("PAGINATION_DURATION", "120s", "PAGINATION_WARMUP", "60s", "PAGINATION_VUS", "10", "PAGINATION_SCENARIOS", "shallow,medium,deep"),
    "wfs-getfeature": ("WFS_GETFEATURE_DURATION", "120s", "WFS_GETFEATURE_WARMUP", "60s", "WFS_GETFEATURE_VUS", "10", "WFS_GETFEATURE_SCENARIOS", "base,small,medium,large"),
    "wfs-filtered": ("WFS_FILTERED_DURATION", "120s", "WFS_FILTERED_WARMUP", "60s", "WFS_FILTERED_VUS", "10", "WFS_FILTERED_SCENARIOS", "equality,range,like"),
    "wms-getmap": ("WMS_GETMAP_DURATION", "120s", "WMS_GETMAP_WARMUP", "60s", "WMS_GETMAP_VUS", "10", "WMS_GETMAP_SCENARIOS", "small,medium,large"),
    "wms-reprojection": ("WMS_REPROJECTION_DURATION", "120s", "WMS_REPROJECTION_WARMUP", "60s", "WMS_REPROJECTION_VUS", "10", "WMS_REPROJECTION_SCENARIOS", "small,medium,large"),
    "wms-getfeatureinfo": ("WMS_GETFEATUREINFO_DURATION", "120s", "WMS_GETFEATUREINFO_WARMUP", "60s", "WMS_GETFEATUREINFO_VUS", "10", "WMS_GETFEATUREINFO_SCENARIOS", "small,medium,large"),
    "wms-filtered": ("WMS_FILTERED_DURATION", "120s", "WMS_FILTERED_WARMUP", "60s", "WMS_FILTERED_VUS", "10", "WMS_FILTERED_SCENARIOS", "equality,range,like"),
    "wmts": ("WMTS_DURATION", "120s", "WMTS_WARMUP", "60s", "WMTS_VUS", "10", "WMTS_SCENARIOS", "z0,z1,z2"),
    "wcs": ("WCS_DURATION", "120s", "WCS_WARMUP", "60s", "WCS_VUS", "10", "WCS_SCENARIOS", "small,medium,large"),
    "geoservices-query": ("GEOSERVICES_QUERY_DURATION", "120s", "GEOSERVICES_QUERY_WARMUP", "60s", "GEOSERVICES_QUERY_VUS", "10", "GEOSERVICES_QUERY_SCENARIOS", "small,medium,large"),
    "geoservices-query-diagnostics": ("GEOSERVICES_DIAG_DURATION", "20s", "GEOSERVICES_DIAG_WARMUP", "15s", None, None, "GEOSERVICES_DIAG_VARIANTS", "medium-full-1vu,medium-full-10vu,medium-attrs-10vu,medium-geom-oid-10vu,large-full-1vu,large-full-10vu,large-attrs-10vu,large-geom-oid-10vu"),
    "geoservices-export": ("GEOSERVICES_EXPORT_DURATION", "120s", "GEOSERVICES_EXPORT_WARMUP", "60s", "GEOSERVICES_EXPORT_VUS", "10", "GEOSERVICES_EXPORT_SCENARIOS", "small,medium,large"),
    "geoservices-identify": ("GEOSERVICES_IDENTIFY_DURATION", "120s", "GEOSERVICES_IDENTIFY_WARMUP", "60s", "GEOSERVICES_IDENTIFY_VUS", "10", "GEOSERVICES_IDENTIFY_SCENARIOS", "small,medium,large"),
    "geoservices-pbf": ("GEOSERVICES_PBF_DURATION", "120s", "GEOSERVICES_PBF_WARMUP", "60s", "GEOSERVICES_PBF_VUS", "10", "GEOSERVICES_PBF_SCENARIOS", "small,medium,large,page1000"),
    "mvt-tiles": ("MVT_DURATION", "120s", "MVT_WARMUP", "60s", "MVT_VUS", "10", "MVT_SCENARIOS", "z4,z8,z12,z14"),
    "cog-export": ("COG_EXPORT_DURATION", "120s", "COG_EXPORT_WARMUP", "60s", "COG_EXPORT_VUS", "10", "COG_EXPORT_SCENARIOS", "small,medium,large,hd512"),
    "mixed-read-write": ("MIXED_RW_DURATION", "120s", "MIXED_RW_WARMUP", "30s", None, None, None, None),
    "rbac-rls": ("RBAC_RLS_DURATION", "120s", "RBAC_RLS_WARMUP", "30s", "RBAC_RLS_VUS", "10", None, None),
}

# These tracks always run every scenario.
FIXED_SCENARIOS = {"mixed-read-write": ["read", "write"], "rbac-rls": ["rbac_rls"]}


def csv_values(name, default):
    return [part.strip() for part in os.environ.get(name, default).split(",") if part.strip()]


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    return int(os.environ.get(name, default))


def duration_seconds(name, default):
    text = os.environ.get(name, default).strip().lower()
    if text.endswith("ms"):
        return float(text.removesuffix("ms")) / 1000
    for unit, seconds in (("s", 1), ("m", 60), ("h", 3600)):
        if text.endswith(unit):
            return float(text.removesuffix(unit)) * seconds
    return float(text)


def reuses_table_totals():
    return os.environ["HONUA_REUSE_TABLE_TOTALS"] == "true"


def cache_tier(test):
    if test == "wmts":
        return os.environ.get("GEOBENCH_WMTS_CACHE_TIER", "native_tile_delivery")
    if test == "mvt-tiles":
        return "native_tile_delivery"
    return os.environ.get("GEOBENCH_CACHE_TIER_DEFAULT", "baseline")


def load_profile(test):
    profile = TEST_PROFILES.get(test)
    if not profile:
        return {}
    duration_env, duration, warmup_env, warmup, vus_env, vus, scenarios_env, scenarios = profile
    entry = {"scenario_duration_seconds": duration_seconds(duration_env, duration),
             "warmup_duration_seconds": duration_seconds(warmup_env, warmup)}
    if vus_env:
        entry["vus"] = env_int(vus_env, vus)
    if scenarios_env:
        entry["selected_scenarios"] = csv_values(scenarios_env, scenarios)
    elif test in FIXED_SCENARIOS:
        entry["selected_scenarios"] = FIXED_SCENARIOS[test]
    return entry


def raster_settings():
    return {"postgis_log_min_duration_statement": os.environ.get("POSTGIS_LOG_MIN_DURATION_STATEMENT") or "-1",
            "window_mode": os.environ["RASTER_WINDOW_MODE"],
            "per_product_warmup": True,
            "separate_drain": True,
            "timeout_seconds": int(os.environ.get("RASTER_TIMEOUT_SECONDS") or "60")}


def concurrent_settings():
    workloads = csv_values("GEOBENCH_CONCURRENT_WORKLOADS", "bbox,equality,range,like")
    canonical = workloads == list(DEFAULT_CONCURRENT_MIX)
    share = round(1 / len(workloads), 6) if workloads else 0
    return {"concurrent_levels": csv_values("GEOBENCH_CONCURRENT_LEVELS", "1,10,50,100"),
            "concurrent_workloads": workloads,
            "concurrent_workload_profile": "canonical_mixed" if canonical else "focused",
            "concurrent_mix": DEFAULT_CONCURRENT_MIX if canonical else dict.fromkeys(workloads, share)}


def id_field(server):
    return os.environ.get("GEOSERVICES_DIAG_ID_FIELD") or ("id" if server == "honua" else "objectid")


def track_settings(test, servers, scenarios):
    if test == "pagination":
        return {"page_offsets": page_offsets(scenarios, os.environ)}
    if test in ("wcs", "cog-export"):
        return raster_settings()
    if test == "wms-filtered":
        return {"filter_encoding": os.environ.get("WMS_FILTERED_ENCODING", "xml")}
    if test == "geoservices-query-diagnostics":
        return {"id_field_by_server": {server: id_field(server) for server in servers}}
    if test == "mvt-tiles":
        return {"server_cache_tiers": tile_cache_tiers(test)}
    if test == "wmts":
        return {"server_cache_tiers": tile_cache_tiers(test),
                "wmts_cache_policy": os.environ.get("GEOBENCH_WMTS_CACHE_POLICY", "warm")}
    if test == "concurrent":
        return concurrent_settings()
    return {}


def test_metadata(test, servers):
    entry = {"cache_tier": cache_tier(test)}
    if reuses_table_totals() and entry["cache_tier"] == CACHE_ASSISTED:
        entry["cache_tier_reason"] = REMEMBERED_TOTALS_REASON
    entry.update(load_profile(test))
    entry.update(track_settings(test, servers, entry.get("selected_scenarios")))
    if controls := query_env(test):
        entry["point_query_env"] = {name: os.environ.get(name) for name in controls}
    return entry


def recorded_nonce(path):
    """A resumed run keeps its nonce, so its receipts stay valid until they are replaced."""
    return json.loads(path.read_text()).get("run_nonce") if path.exists() else None


def honua_tuning():
    return {
        "max_concurrent_queries": env_int("GEOBENCH_HONUA_MAX_CONCURRENT_QUERIES", "6"),
        "max_connection_pool_size": env_int("GEOBENCH_HONUA_MAX_CONNECTION_POOL_SIZE", "6"),
        "min_connection_pool_size": env_int("GEOBENCH_HONUA_MIN_CONNECTION_POOL_SIZE", "3"),
        "adaptive_admission_enabled": env_bool("GEOBENCH_HONUA_ADAPTIVE_ADMISSION_ENABLED"),
        "adaptive_admission_min_target": env_int("GEOBENCH_HONUA_ADAPTIVE_ADMISSION_MIN_TARGET", "3"),
        "adaptive_admission_max_target": env_int("GEOBENCH_HONUA_ADAPTIVE_ADMISSION_MAX_TARGET", "6"),
        "adaptive_admission_initial_target": env_int("GEOBENCH_HONUA_ADAPTIVE_ADMISSION_INITIAL_TARGET", "6"),
        "adaptive_admission_target_duration_ms": env_int("GEOBENCH_HONUA_ADAPTIVE_ADMISSION_TARGET_DURATION_MS", "100"),
        "adaptive_admission_update_interval_ms": env_int("GEOBENCH_HONUA_ADAPTIVE_ADMISSION_UPDATE_INTERVAL_MS", "1000"),
        "response_caching_enabled": False,
        "reuse_table_totals": reuses_table_totals(),
        "rate_limiting_enabled": False,
        **requested_policies(os.environ),
    }


def honua_key_provider():
    return {"key_provider": "test-kms" if uses_test_kms(os.environ.get("COMPOSE_FILE", "")) else "configured"}


def geoserver_tuning():
    return {
        "logging_profile": GEOSERVER_LOGGING_PROFILE,
        "gsr_enabled": env_bool("GEOBENCH_GEOSERVER_GSR_ENABLED"),
        "max_connections": env_int("GEOBENCH_GEOSERVER_MAX_CONNECTIONS", "6"),
        "min_connections": env_int("GEOBENCH_GEOSERVER_MIN_CONNECTIONS", "3"),
        "prepared_statements": env_bool("GEOBENCH_GEOSERVER_PREPARED_STATEMENTS", True),
        "max_open_prepared_statements": env_int("GEOBENCH_GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS", "50"),
        "extra_java_opts": os.environ["GEOBENCH_GEOSERVER_EXTRA_JAVA_OPTS"],
    }


def load_generator():
    if os.environ.get("GEOBENCH_GENERATOR_HOST"):
        return {"load_generator": json.loads(os.environ["GEOBENCH_GENERATOR_METADATA"])}
    if os.environ.get("GEOBENCH_RASTER_GENERATOR_HOST"):
        return {"load_generator": {"mode": "ssh", "receipt_glob": "generators/*-run*.json"}}
    return {}


def run_metadata(nonce):
    servers = os.environ.get("GEOBENCH_SERVERS", "").split()
    return {
        "run_nonce": nonce,
        "servers": servers,
        BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE,
        "runs": env_int("GEOBENCH_RUNS", "0"),
        "audit_shapes": env_int("GEOBENCH_AUDIT_SHAPES", "0"),
        "default_cache_tier": os.environ.get("GEOBENCH_CACHE_TIER_DEFAULT", "baseline"),
        "wmts_cache_policy": os.environ.get("GEOBENCH_WMTS_CACHE_POLICY", "warm"),
        "bbox_tolerance_deg": float(os.environ.get("GEOBENCH_BBOX_TOLERANCE_DEG", "0.0001")),
        "measurement_policy": {
            "response_body_policy": "k6 discards default bodies; measured feature requests set responseType=text so checks can validate payload semantics",
            "spatial_bbox_semantics": "viewport_windowing",
            "spatial_response_caching_default": False,
            "concurrent_mix": DEFAULT_CONCURRENT_MIX,
        },
        "server_images": {name: os.environ[f"GEOBENCH_{name.upper()}_IMAGE"]
                          for name in ("honua", "geoserver", "qgis", "postgis", "k6")},
        "server_tuning": {"honua": {**honua_tuning(), **(honua_key_provider() if "honua" in servers else {})},
                          "geoserver": geoserver_tuning()},
        "tests": {test: test_metadata(test, servers) for test in os.environ.get("GEOBENCH_TESTS", "").split()},
        **load_generator(),
    }


def main():
    output = Path(sys.argv[1])
    output.write_text(json.dumps(run_metadata(recorded_nonce(output) or secrets.token_hex(16)), indent=2))


if __name__ == "__main__":
    main()
