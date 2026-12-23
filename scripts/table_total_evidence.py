#!/usr/bin/env python3
"""Show, before the load, that a baseline Honua run counts the table for every request.

The requested setting proves nothing by itself. An image can ignore it and a
Compose override can replace it. The container receipt records the setting that
the container received, and the probe records what PostgreSQL executed.
"""

import argparse
import importlib
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from benchmark_config import (
    CACHE_ASSISTED,
    NO_TOTAL_TRACKS,
    NOT_APPLICABLE,
    REMEMBERED_TOTALS_REASON,
    UNVERIFIED,
)
from evidence_json import unique_json
from feature_sql_evidence import PROBE_END, raise_log, validate_total_probe
from sql_tracing import psql, traced_statements

RUNTIME = "honua-runtime.json"
PROBE_LOG = "honua-table-total-probe.log"
PROBE_RECEIPT = "honua-table-total-probe.json"
# These tracks request an exact total of the whole table. Every other track
# filters, uses a bounding box or returns no total.
WFS_BASE = ("wfs-getfeature", "base")
DEFAULT_ROUTE = ("pagination", "shallow")


def needs_probe(metadata):
    """Whether any track can ask for features. Unknown tracks count as one that can."""
    tests = set(metadata.get("tests") or {})
    return not tests or not tests <= NO_TOTAL_TRACKS


def required_routes(metadata):
    """Every measured request with an unfiltered total, or one page when no track has one."""
    tests = metadata["tests"]
    routes = [("pagination", name) for name in tests.get("pagination", {}).get("selected_scenarios", ())]
    if WFS_BASE[1] in tests.get(WFS_BASE[0], {}).get("selected_scenarios", ()):
        routes.append(WFS_BASE)
    if "pagination" in tests and not any(suite == "pagination" for suite, _ in routes):
        raise ValueError("Pagination run without recorded scenarios")
    if WFS_BASE[0] in tests and "selected_scenarios" not in tests[WFS_BASE[0]]:
        raise ValueError("WFS run without recorded scenarios")
    return ["/".join(route) for route in routes or [DEFAULT_ROUTE]]


def required_requests(metadata):
    """More requests than pooled connections, so at least one session answers two of them."""
    return int(metadata["server_tuning"]["honua"]["max_connection_pool_size"]) + 2


def load(directory, name):
    return unique_json((Path(directory) / name).read_text(encoding="utf-8"), name)


def container_setting(directory, metadata):
    """The setting the container received. Reject one that differs from the request."""
    actual = load(directory, RUNTIME)["services"]["honua"].get("reuse_table_totals")
    requested = metadata["server_tuning"]["honua"].get("reuse_table_totals")
    if actual not in (True, False):
        raise ValueError("The Honua container receipt does not show whether table totals were reused")
    if actual is not requested:
        raise ValueError(f"The run requested table total reuse {requested} but the Honua container received {actual}")
    return actual


def verify(directory, metadata):
    """Replay the receipts of one run. Return None when Honua does not take part."""
    if "honua" not in metadata.get("servers", ["honua"]):
        return None
    if not needs_probe(metadata):
        return {"tier": NOT_APPLICABLE, "reason": None}
    try:
        if container_setting(directory, metadata):
            return {"tier": CACHE_ASSISTED, "reason": REMEMBERED_TOTALS_REASON}
        receipt = load(directory, PROBE_RECEIPT)
        routes, requests = required_routes(metadata), required_requests(metadata)
        if (receipt["routes"], receipt["requests_per_route"]) != (routes, requests):
            raise ValueError("The table total probe did not cover every measured request")
        if receipt["honua_image_id"] != load(directory, RUNTIME)["services"]["honua"]["image_id"]:
            raise ValueError("The table total probe ran on another Honua image")
        validate_total_probe((Path(directory) / PROBE_LOG).read_text(encoding="utf-8"), routes, requests)
    except FileNotFoundError as exc:
        return {"tier": UNVERIFIED, "reason": f"Missing evidence that Honua counted the table for each request ({Path(exc.filename).name})"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"tier": UNVERIFIED, "reason": f"No valid evidence that Honua counted the table for each request: {exc}"}
    return {"tier": "baseline", "reason": None}


def check_resume(directory, reuse):
    """Refuse to add to results that were measured with another or an unproven setting."""
    directory = Path(directory)
    if not any(directory.glob("honua-*-run*.json")):
        return None
    metadata = load(directory, "benchmark-metadata.json")
    recorded = metadata["server_tuning"]["honua"].get("reuse_table_totals")
    if recorded is not reuse:
        raise ValueError(f"These Honua results were recorded with table total reuse {recorded}, not {reuse}. Use a fresh result directory")
    found = verify(directory, metadata)
    if found["tier"] not in {CACHE_ASSISTED if reuse else "baseline", NOT_APPLICABLE}:
        raise ValueError(f"These Honua results cannot be resumed. {found['reason']}")
    return load(directory, RUNTIME)["services"]["honua"]["image_id"]


def run(*args, **options):
    return subprocess.check_output(args, text=True, **options).strip()


def request_urls(routes):
    audit = importlib.import_module("response-shape-audit")
    server = audit.server_config("honua")
    urls = {}
    for route in routes:
        suite, scenario = route.split("/")
        offset = audit.page_offset(scenario, audit.os.environ) if suite == "pagination" else None
        urls[route] = audit.point_request(server, suite, scenario, offset)["url"]
    return urls


def fetch(url):
    # The timed WFS and OGC requests also ask for an uncompressed body.
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity", "Accept": "application/geo+json, application/json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        body = json.load(response)
        if response.status != 200 or not isinstance(body.get("numberMatched"), int):
            raise ValueError(f"No exact total in the response from {url}")


def probe(directory, metadata, *, resumed_image=None):
    """Trace identical requests for every measured route. Any gap raises."""
    directory = Path(directory)
    image = load(directory, RUNTIME)["services"]["honua"]["image_id"]
    if resumed_image and image != resumed_image:
        raise ValueError("The existing Honua results were measured on another image. Use a fresh result directory")
    if container_setting(directory, metadata) or not needs_probe(metadata):
        return
    routes, requests = required_routes(metadata), required_requests(metadata)
    urls = request_urls(routes)
    database = run("docker", "compose", "--profile", "honua", "ps", "-q", "postgis-honua")
    show = ("docker", "exec", database, "psql", "-U", "geobench", "-d", "geobench", "-Atc", "SHOW log_min_duration_statement")
    previous = run(*show)

    def mark(route, number):
        psql(run, database, raise_log(f"'geobench table total probe {route} request {number}'"))

    with traced_statements(run, database, directory / PROBE_LOG,
                           {"log_min_duration_statement": 0}, {"log_min_duration_statement": f"'{previous}'"}):
        for route in routes:
            for number in range(1, requests + 1):
                mark(route, number)
                fetch(urls[route])
        mark(PROBE_END, 0)
    if run(*show) != previous:
        raise ValueError("Statement logging was not restored after the table total probe")
    receipt = {"routes": routes, "requests_per_route": requests, "honua_image_id": image, "urls": urls}
    (directory / PROBE_RECEIPT).write_text(json.dumps(receipt, indent=2) + "\n")
    found = verify(directory, metadata)
    if found["tier"] != "baseline":
        raise ValueError(found["reason"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "check-resume"))
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--reuse", choices=("true", "false"), default="false")
    parser.add_argument("--resumed-image", default="")
    args = parser.parse_args()
    try:
        if args.action == "check-resume":
            print(check_resume(args.results_dir, args.reuse == "true") or "")
        else:
            probe(args.results_dir, load(args.results_dir, "benchmark-metadata.json"), resumed_image=args.resumed_image)
            print("  Table total check complete")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: Honua table total check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
