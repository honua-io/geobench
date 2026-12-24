#!/usr/bin/env python3
"""Audit a GeoBench result directory for publishability gotchas."""

from __future__ import annotations

import argparse
import importlib
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import table_total_evidence
from benchmark_config import OMITTED_TOTALS, PAGE_TRACKS, omitted_totals
from evidence_json import unique_json
from geoserver_logging import verified_geoserver_logging
from identify_tolerance import measured_unsupported
from raster_source_evidence import audited_shape_entries, compare_raster_evidence

# Replay the same fixture contract without consulting the replay host's scenario overrides.
shapes = importlib.import_module("response-shape-audit")
# Shape probes run on the SUT, even when the timed generator connects via SSH.
# The runner binds GeoServer to IPv4 loopback. Standalone probes also use localhost.
POINT_ORIGINS = {
    "honua": ("http://localhost:8081",),
    "geoserver": ("http://localhost:8082", "http://127.0.0.1:8082"),
}
POINT_SERVERS = set(POINT_ORIGINS)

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

SERVER_CARD_FILES = {
    "honua": "honua.json",
    "geoserver": "geoserver.json",
    "qgis": "qgis-server.json",
}


def supports_test(server: str, test: str) -> bool:
    if test in {"attribute-filter", "spatial-bbox", "concurrent", "pagination", "wfs-getfeature"}:
        return True
    if test in {"wfs-filtered", "wms-filtered"}:
        return server in {"honua", "geoserver"}
    if test in {"wms-getmap", "wms-reprojection", "wms-getfeatureinfo"}:
        return server in {"honua", "geoserver", "qgis"}
    if test in {"wmts", "wcs", "mvt-tiles", "cog-export", "geoservices-pbf"}:
        return server in {"honua", "geoserver"}
    if test in {"geoservices-query", "geoservices-query-diagnostics", "geoservices-identify", "geoservices-export"}:
        return server in {"honua", "geoserver"}
    if test in {"mixed-read-write", "rbac-rls"}:
        return server == "honua"
    return False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results-dir", required=True)
    parser.add_argument("--servers", default="", help="Comma-separated server filter")
    parser.add_argument("--min-runs", type=int, default=5)
    parser.add_argument("--strict-equal-db-budget", action="store_true")
    parser.add_argument("--strict-payload-comparable", action="store_true")
    parser.add_argument("--allow-adaptive", action="store_true")
    return parser.parse_args()


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = unique_json(path.read_text(encoding="utf-8"), path.name)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def comparable_value(entry: dict[str, Any], key: str) -> Any:
    value = entry.get(key)
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, dict):
        return tuple(sorted(value.items()))
    return value


def point_response_error(entry: dict[str, Any]) -> str | None:
    content_type = entry.get("content_type")
    if (not isinstance(content_type, str)
            or content_type.partition(";")[0].strip().lower() not in ("application/json", "application/geo+json")):
        return "Unexpected point response content type"
    if type(entry.get("bytes")) is not int or entry["bytes"] <= 0:
        return "Invalid point response byte count"
    digest = entry.get("sha256")
    if not is_sha256(digest) or digest == shapes.sha256_bytes(b""):
        return "Invalid point response SHA-256"
    return None


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) is not None


def point_url_error(entry: dict[str, Any], expected_url: str, origins: tuple[str, ...], strict: bool) -> str | None:
    try:
        raw = entry.get("url")
        if not isinstance(raw, str) or any(ord(char) <= 32 for char in raw):
            return "Invalid point request URL"
        url = urlsplit(raw)
        target = urlsplit(expected_url)
        if (strict or "point_fixture_sha256" in entry) and f"{url.scheme}://{url.netloc}" not in origins:
            return "Point request differs from the standard server endpoint"
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.fragment or url.path != target.path
                or parse_qs(url.query, strict_parsing=True, keep_blank_values=True) != parse_qs(target.query)):
            return "Point request differs from the scenario fixture"
    except (AttributeError, TypeError, ValueError):
        return "Invalid point request URL"
    return None


def point_count_error(entry: dict[str, Any], matched: int, returned: int) -> str | None:
    counts = {"number_matched": matched, "number_returned": returned, "feature_count": returned}
    if "total_features" in entry:
        counts["total_features"] = matched
    for key, expected in counts.items():
        if type(entry.get(key)) is not int or entry[key] != expected:
            return f"Expected {key}={expected}"
    return None


def point_rows_error(entry: dict[str, Any], returned: int, offset: int) -> str | None:
    """Check the type, the identity and the order of the returned rows."""
    suite = entry["suite"]
    expected_types = shapes.POINT_TYPES if returned else {}
    if (entry.get("first_feature_geometry_type") != ("Point" if returned else None)
            or entry.get("first_feature_property_keys") != sorted(expected_types)
            or entry.get("first_feature_property_types") != expected_types):
        return "Point geometry or properties differ from the fixture"
    ids = entry.get("point_ids")
    if (not isinstance(ids, list) or len(ids) != returned
            or any(type(i) is not int or not 1 <= i <= 100_000 for i in ids) or len(set(ids)) != returned):
        return "Missing, invalid or duplicate point rows"
    sample = entry.get("feature_id_sample")
    if (not isinstance(sample, list) or len(sample) != min(5, returned)
            or any(not shapes.matches_point_id(value, ids[i]) for i, value in enumerate(sample))):
        return "Point ID sample differs from the validated rows"
    if suite == "pagination" and ids != list(range(offset + 1, offset + 1 + returned)):
        return "Ordered page IDs differ from the fixture"
    short = shapes.SHORT_POINT_IDS.get((suite, entry.get("request")))
    if short and sorted(ids) != short:
        return "Point IDs differ from the complete bbox result"
    return None


def point_record_error(entry: dict[str, Any]) -> str | None:
    """Check the digest of every returned row, against the pinned fixture when the sample names one."""
    ids = entry["point_ids"]
    records = entry.get("point_record_sha256_by_id")
    if not isinstance(records, dict) or records.keys() != {str(i) for i in ids}:
        return "Missing or unexpected point record digests"
    for identifier, digest in records.items():
        if not is_sha256(digest):
            return f"Invalid point record or fixture mismatch for ID {identifier}"
    if "point_fixture_sha256" not in entry:
        return None
    pin = entry["point_fixture_sha256"]
    if pin != shapes.SMALL:
        return "Unknown point fixture"
    scenario = entry.get("request")
    try:
        rows = shapes.point_fixture_rows(pin, replay=True)
        bounds = shapes.point_bounds(entry["suite"], scenario)
        for identifier in ids:
            expected_digest = shapes.point_fixture_digest(rows, identifier, scenario, bounds)
            if expected_digest is None:
                return f"Point ID {identifier} outside the scenario filter or bounds"
            if records[str(identifier)] != expected_digest:
                return f"Point coordinates or attributes differ from the fixture for ID {identifier}"
    except (OSError, ValueError) as exc:
        return f"Cannot verify pinned point fixture: {exc}"
    return None


def point_sample_error(
    entry: dict[str, Any], *, strict: bool = False, controls: dict[str, Any] | None = None,
) -> str | None:
    """Return the first difference between one sampled response and its scenario."""
    suite, scenario = entry["suite"], entry.get("request")
    matched = shapes.POINT_COUNTS[suite].get(scenario)
    if matched is None:
        return "Unknown point scenario"
    server = entry["server"]
    if controls is None:
        controls = {}
    if not isinstance(controls, dict):
        return "Invalid point query settings"
    pin = controls.get("GEOBENCH_POINT_FIXTURE_SHA256")
    if pin not in (None, "") and (pin != shapes.SMALL or entry.get("point_fixture_sha256") != pin):
        return "Missing or invalid point fixture check"
    try:
        offset = shapes.page_offset(scenario, controls) if suite == "pagination" else 0
    except ValueError as exc:
        return str(exc)
    origins = POINT_ORIGINS[server]
    spec = shapes.point_request(shapes.ServerConfig(server, origins[0]), suite, scenario, offset)
    if entry.get("family") != "feature" or entry.get("protocol") != spec["protocol"]:
        return "Unexpected point protocol"
    returned = min(max(matched - offset, 0), 100)
    return (point_response_error(entry)
            or point_url_error(entry, spec["url"], origins, strict)
            or point_count_error(entry, matched, returned)
            or point_rows_error(entry, returned, offset)
            or point_record_error(entry))


def compare_shape_group(
    entries: list[dict[str, Any]], *, strict: bool = False, controls: dict[str, Any] | None = None,
) -> tuple[str, str]:
    point_records: dict[str, str] = {}
    point_pins = set()
    for entry in entries:
        if entry.get("suite") in shapes.POINT_COUNTS and entry.get("server") in POINT_SERVERS:
            if type(entry.get("status")) is not int or entry["status"] != 200:
                return "Blocked", "Point sample did not return HTTP 200"
            if error := point_sample_error(entry, strict=strict, controls=controls):
                return "Not comparable", f"{entry['server']}: {error}"
            point_pins.add(entry.get("point_fixture_sha256"))
            if len(point_pins) > 1:
                return "Not comparable", "Point samples disagree on fixture verification"
            # Pinned samples have already been checked against SQL, including IDs
            # unique to one server. Also compare shared IDs for unpinned diagnostics.
            for identifier, digest in entry["point_record_sha256_by_id"].items():
                if point_records.setdefault(identifier, digest) != digest:
                    return "Not comparable", f"Point coordinates or attributes differ for ID {identifier}"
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
        for key in (
            "point_records_sha256",
            "feature_count",
            "first_feature_geometry_type",
            "first_feature_property_keys",
            "first_feature_property_types",
        ):
            values = {comparable_value(entry, key) for entry in entries}
            if len(values) > 1:
                return "Not comparable", f"Core payload drift in {key}"
        return "Comparable", "Core payload shape matches or differs only in metadata"

    return compare_raster_evidence(entries)


def add(findings: list[tuple[str, str]], severity: str, message: str) -> None:
    findings.append((severity, message))


def parse_metric_name(metric_name: str) -> tuple[str, dict[str, str]]:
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


def scenario_tags(tags: dict[str, str]) -> tuple[tuple[str, str], ...] | None:
    keys = ("bbox_size", "query_type", "concurrency", "workload")
    selected = tuple((key, tags[key]) for key in keys if key in tags)
    return selected or None


def selected_servers(metadata: dict[str, Any], raw_filter: str) -> list[str]:
    if raw_filter.strip():
        return [part.strip() for part in raw_filter.split(",") if part.strip()]
    servers = metadata.get("servers")
    if isinstance(servers, list):
        return [str(server) for server in servers]
    return []


def audit_metadata(
    findings: list[tuple[str, str]],
    metadata: dict[str, Any],
    servers: list[str],
    args: argparse.Namespace,
) -> None:
    if not metadata:
        add(findings, "FAIL", "missing benchmark-metadata.json")
        return

    runs = metadata.get("runs")
    if not isinstance(runs, int) or runs < args.min_runs:
        add(findings, "WARN", f"runs={runs!r}; publishable median profile expects at least {args.min_runs}")

    tests = metadata.get("tests") if isinstance(metadata.get("tests"), dict) else {}
    default_cache_tier = str(metadata.get("default_cache_tier", "baseline"))
    if default_cache_tier not in {"baseline", "warm_service"}:
        selected_spatial = sorted(set(tests) & SPATIAL_CACHE_SENSITIVE_TESTS)
        if selected_spatial:
            add(
                findings,
                "FAIL",
                f"default_cache_tier={default_cache_tier!r} with spatial/render tests {selected_spatial}",
            )

    durations = {
        (entry.get("warmup_duration_seconds"), entry.get("scenario_duration_seconds"))
        for entry in tests.values()
        if isinstance(entry, dict) and "scenario_duration_seconds" in entry
    }
    if len(durations) > 1:
        add(findings, "WARN", f"mixed warmup/measurement windows in one result: {sorted(durations)}")

    tuning = metadata.get("server_tuning") if isinstance(metadata.get("server_tuning"), dict) else {}
    honua = tuning.get("honua") if isinstance(tuning.get("honua"), dict) else {}
    geoserver = tuning.get("geoserver") if isinstance(tuning.get("geoserver"), dict) else {}

    if "honua" in servers and honua:
        if honua.get("response_caching_enabled") is True and default_cache_tier == "baseline":
            add(findings, "FAIL", "Honua response caching enabled in a baseline result")
        if honua.get("adaptive_admission_enabled") is True and not args.allow_adaptive:
            add(findings, "WARN", "Honua adaptive admission enabled; publish as a named adaptive profile")
        if honua.get("max_concurrent_queries") != honua.get("max_connection_pool_size"):
            add(
                findings,
                "WARN",
                "Honua active-query cap and pool ceiling differ: "
                f"{honua.get('max_concurrent_queries')} vs {honua.get('max_connection_pool_size')}",
            )

    if {"honua", "geoserver"}.issubset(set(servers)) and honua and geoserver:
        honua_budget = honua.get("max_concurrent_queries")
        geoserver_budget = geoserver.get("max_connections")
        if honua_budget != geoserver_budget:
            severity = "FAIL" if args.strict_equal_db_budget else "WARN"
            add(
                findings,
                severity,
                "DB active budget differs between Honua and GeoServer: "
                f"Honua max_concurrent_queries={honua_budget}, "
                f"GeoServer max_connections={geoserver_budget}",
            )


def audit_table_totals(findings: list[tuple[str, str]], results_dir: Path, metadata: dict[str, Any], servers: list[str]) -> None:
    """Fail unless the container receipt and the probe support the declared tier."""
    if "honua" not in servers:
        return
    found = table_total_evidence.verify(results_dir, {**metadata, "servers": servers})
    if problem := table_total_evidence.contradiction(found, metadata):
        add(findings, "FAIL", f"Honua table total reuse: {problem}")
    elif PAGE_TRACKS.intersection(metadata.get("tests") or {}) and (gap := omitted_totals(found)):
        add(findings, "WARN", f"Diagnostic configuration {OMITTED_TOTALS}: {gap}. Honua leads and ties on page tracks are not wins")


def audit_system_cards(findings: list[tuple[str, str]], results_dir: Path, servers: list[str]) -> None:
    cards_dir = results_dir / "system-cards"
    for server in servers:
        card_name = SERVER_CARD_FILES.get(server)
        if card_name and not (cards_dir / card_name).exists():
            add(findings, "WARN", f"missing copied system card: system-cards/{card_name}")


def audit_run_counts(
    findings: list[tuple[str, str]],
    results_dir: Path,
    servers: list[str],
    metadata: dict[str, Any],
    min_runs: int,
) -> None:
    tests = metadata.get("tests") if isinstance(metadata.get("tests"), dict) else {}
    measured = measured_unsupported(results_dir, metadata)
    for server in servers:
        for test in tests:
            if not supports_test(server, test) or test in measured.get(server, {}):
                continue
            count = len(list(results_dir.glob(f"{server}-{test}-run[0-9]*.json")))
            if count < min_runs:
                add(findings, "WARN", f"incomplete run count for {server}/{test}: {count}/{min_runs}")


def audit_nonzero_scenario_samples(
    findings: list[tuple[str, str]],
    results_dir: Path,
    servers: list[str],
    min_runs: int,
) -> None:
    sample_runs: dict[tuple[str, str, tuple[tuple[str, str], ...]], set[str]] = defaultdict(set)
    zero_runs: dict[tuple[str, str, tuple[tuple[str, str], ...]], list[str]] = defaultdict(list)

    for server in servers:
        for path in sorted(results_dir.glob(f"{server}-*-run[0-9]*.json")):
            rest = path.name[len(server) + 1:]
            if "-run" not in rest:
                continue
            test = rest.rsplit("-run", 1)[0]
            data = load_json(path)
            metrics = data.get("metrics") if isinstance(data.get("metrics"), dict) else {}
            for metric_name, metric in metrics.items():
                base, tags = parse_metric_name(str(metric_name))
                if base != "http_reqs" or not isinstance(metric, dict):
                    continue
                tag_key = scenario_tags(tags)
                if tag_key is None:
                    continue
                key = (server, test, tag_key)
                count = metric.get("count")
                try:
                    numeric_count = float(count)
                except (TypeError, ValueError):
                    continue
                if numeric_count > 0:
                    sample_runs[key].add(path.name)
                else:
                    zero_runs[key].append(path.name)

    for key in sorted(set(sample_runs) | set(zero_runs), key=str):
        server, test, tags = key
        nonzero = len(sample_runs.get(key, set()))
        if nonzero < min_runs:
            tag_text = ",".join(f"{name}={value}" for name, value in tags)
            zero_text = ", ".join(zero_runs.get(key, [])[:3])
            suffix = f"; zero-count runs include {zero_text}" if zero_text else ""
            add(
                findings,
                "WARN",
                f"nonzero scenario samples below target for {server}/{test} [{tag_text}]: "
                f"{nonzero}/{min_runs}{suffix}",
            )


def audit_run_errors(
    findings: list[tuple[str, str]],
    results_dir: Path,
    servers: list[str],
) -> None:
    for server in servers:
        for path in sorted(results_dir.glob(f"{server}-*-run[0-9]*.json")):
            rest = path.name[len(server) + 1:]
            if "-run" not in rest:
                continue
            test = rest.rsplit("-run", 1)[0]
            data = load_json(path)
            metrics = data.get("metrics") if isinstance(data.get("metrics"), dict) else {}
            seen: set[tuple[str, tuple[tuple[str, str], ...] | None]] = set()
            for metric_name, metric in metrics.items():
                base, tags = parse_metric_name(str(metric_name))
                if base not in {"errors", "http_req_failed"} or not isinstance(metric, dict):
                    continue
                tag_key = scenario_tags(tags)
                duplicate_key = (path.name, tag_key)
                if duplicate_key in seen:
                    continue
                value = metric.get("value")
                try:
                    error_rate = float(value)
                except (TypeError, ValueError):
                    continue
                if error_rate <= 0:
                    continue
                seen.add(duplicate_key)
                tag_text = (
                    "overall"
                    if tag_key is None
                    else ",".join(f"{name}={value}" for name, value in tag_key)
                )
                add(
                    findings,
                    "WARN",
                    f"nonzero error rate in {path.name} {test} [{tag_text}]: {error_rate * 100:.3f}%",
                )


def audit_payload_shapes(
    findings: list[tuple[str, str]],
    results_dir: Path,
    servers: list[str],
    metadata: dict[str, Any],
    args: argparse.Namespace,
) -> None:
    groups: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = defaultdict(list)
    audit_shapes = metadata.get("audit_shapes", 0)
    tests = metadata.get("tests") if isinstance(metadata.get("tests"), dict) else {}
    coverage_suites = {"wcs", "cog-export"}
    coverage_samples = {server: set() for server in servers if server in ("honua", "geoserver")}
    coverage_severity = "FAIL" if args.strict_payload_comparable else "WARN"
    point_samples = {server: set() for server in POINT_SERVERS.intersection(servers)}
    expected_points = set()
    for suite in shapes.POINT_COUNTS.keys() & tests.keys():
        key = "concurrent_workloads" if suite == "concurrent" else "selected_scenarios"
        selected = tests[suite].get(key) if isinstance(tests[suite], dict) else None
        if not isinstance(selected, list) or not selected or not all(isinstance(name, str) for name in selected):
            selected = list(shapes.POINT_COUNTS[suite])
        expected_points.update((suite, name) for name in selected)
    for server in servers:
        path = results_dir / f"{server}-response-shapes.json"
        if audit_shapes and not path.exists():
            add(findings, "WARN", f"missing response-shape audit for {server}")
            continue
        try:
            data = load_json(path)
        except ValueError as exc:
            add(findings, coverage_severity, f"invalid response-shape audit for {server}: {exc}")
            continue
        for entry in audited_shape_entries(data, server):
            if server in point_samples and entry.get("suite") in shapes.POINT_COUNTS:
                suite, name = entry["suite"], entry.get("request")
                if not isinstance(name, str) or data.get("server") != server:
                    add(findings, coverage_severity, f"invalid point sample for {server}/{suite}")
                    continue
                if (suite, name) in point_samples[server]:
                    add(findings, coverage_severity, f"duplicate response-shape sample for {server}/{suite}/{name}")
                point_samples[server].add((suite, name))
                expected_points.add((suite, name))
                entry = {**entry, "server": server}
            groups[(entry.get("family"), entry.get("suite"), entry.get("request"))].append(entry)
            if server in coverage_samples and entry.get("suite") in coverage_suites:
                coverage_samples[server].add((entry["suite"], entry.get("request")))

    if point_samples and expected_points:
        if point_samples.keys() != POINT_SERVERS:
            add(findings, coverage_severity, "point comparison requires both Honua and GeoServer samples")
        for server, actual in point_samples.items():
            for suite, name in sorted(expected_points - actual):
                add(findings, coverage_severity, f"missing response-shape sample for {server}/{suite}/{name}")

    if audit_shapes or coverage_suites.intersection(tests):
        expected = set().union(*coverage_samples.values())
        if isinstance(tests, dict):
            for suite in coverage_suites.intersection(tests):
                selected = tests[suite].get("selected_scenarios", []) if isinstance(tests[suite], dict) else []
                expected.update((suite, request) for request in selected)
        for server, actual in coverage_samples.items():
            for suite in sorted(coverage_suites.intersection(tests)):
                if not any(sample[0] == suite for sample in expected):
                    add(findings, coverage_severity, f"missing response-shape samples for {server}/{suite}")
            for suite, request in sorted(expected - actual):
                add(findings, coverage_severity, f"missing response-shape sample for {server}/{suite}/{request}")

    for (_family, suite, request), entries in sorted(groups.items(), key=lambda item: str(item[0])):
        controls = tests[suite].get("point_query_env") if isinstance(tests.get(suite), dict) else None
        verdict, note = compare_shape_group(entries, strict=args.strict_payload_comparable, controls=controls)
        if verdict in ("Not comparable", "Partial") or (
            verdict == "Blocked" and (suite in coverage_suites or suite in shapes.POINT_COUNTS)
        ):
            add(findings, coverage_severity, f"payload {verdict.lower()} for {suite}/{request}: {note}")


def main() -> int:
    args = parse_args()
    results_dir = Path(args.results_dir)
    metadata = load_json(results_dir / "benchmark-metadata.json")
    servers = selected_servers(metadata, args.servers)
    findings: list[tuple[str, str]] = []

    if not servers:
        add(findings, "FAIL", "no servers selected or recorded in metadata")
    else:
        audit_metadata(findings, metadata, servers, args)
        if "geoserver" in servers:
            try:
                verified_geoserver_logging(results_dir, metadata)
            except (OSError, ValueError) as error:
                add(findings, "FAIL", f"GeoServer logging evidence rejected: {error}")
        audit_table_totals(findings, results_dir, metadata, servers)
        audit_system_cards(findings, results_dir, servers)
        audit_run_counts(findings, results_dir, servers, metadata, args.min_runs)
        audit_nonzero_scenario_samples(findings, results_dir, servers, args.min_runs)
        audit_run_errors(findings, results_dir, servers)
        audit_payload_shapes(findings, results_dir, servers, metadata, args)

    if findings:
        for severity, message in findings:
            print(f"{severity}: {message}")
    else:
        print("PASS: no fairness gotchas detected")

    return 1 if any(severity == "FAIL" for severity, _ in findings) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as exc:
        sys.exit(f"FAIL: {exc}")
