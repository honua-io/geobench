#!/usr/bin/env python3
"""Show, before the load, that a baseline Honua run reuses no table total.

The requested setting proves nothing by itself. An image can ignore it and a
Compose override can replace it. The container receipt records the setting that
the container received, and the probe records what PostgreSQL executed. The
container's count policy decides what each response must hold: an exact total
that PostgreSQL counted for that request, or no total.
"""

import argparse
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from benchmark_config import (
    CACHE_ASSISTED,
    NO_TOTAL_TRACKS,
    NOT_APPLICABLE,
    REMEMBERED_TOTALS_REASON,
    UNVERIFIED,
)
from evidence_json import unique_json
from point_query_evidence import POLICIES
from postgres_statement_log import raise_log
from sql_tracing import psql, traced_statements
from table_total_probe import (
    PROBE_END,
    redact_probe_log,
    validate_total_probe,
)

RUNTIME = "honua-runtime.json"
PROBE_LOG = "honua-table-total-probe.log"
PROBE_RECEIPT = "honua-table-total-probe.json"
# These tracks request an exact total of the whole table. Every other track
# filters, uses a bounding box or returns no total.
WFS_BASE = ("wfs-getfeature", "base")
DEFAULT_ROUTE = ("pagination", "shallow")
NONCE = re.compile(r"[0-9a-f]{32}")


class CountPolicy(NamedTuple):
    """Where one protocol's count policy is requested, and its value when no total is returned."""
    metadata_key: str
    environment: str
    setting: str
    omits_total: str


OGC_POLICY = CountPolicy("number_matched_policy", "HONUA_NUMBER_MATCHED_POLICY",
                         POLICIES["HONUA_NUMBER_MATCHED_POLICY"], "OmitWhenExpensive")
WFS_POLICY = CountPolicy("wfs_number_matched_policy", "HONUA_WFS_NUMBER_MATCHED_POLICY",
                         POLICIES["HONUA_WFS_NUMBER_MATCHED_POLICY"], "UnknownWhenExpensive")


def requested_policies(environment):
    return {policy.metadata_key: environment.get(policy.environment) or "Exact"
            for policy in (OGC_POLICY, WFS_POLICY)}


def runtime_name(server):
    return f"{server}-runtime.json"


def requests_name(server):
    """The receipt of the untraced requests that match Honua's probe."""
    return f"{server}-table-total-requests.json"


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


def container_policies(directory, metadata):
    """The count policies that the container received. Reject one that is unknown or differs from the request."""
    actual = load(directory, RUNTIME)["services"]["honua"]["count_policies"]
    found = {}
    for policy in (OGC_POLICY, WFS_POLICY):
        value, requested = actual.get(policy.setting), metadata["server_tuning"]["honua"].get(policy.metadata_key)
        if value not in ("Exact", policy.omits_total):
            raise ValueError(f"Unsupported or missing Honua count policy {policy.setting}={value}")
        if value != requested:
            raise ValueError(f"The run requested {policy.setting}={requested} but the Honua container received {value}")
        found[policy.setting] = value
    return found


def route_policies(directory, metadata):
    policies = container_policies(directory, metadata)
    return {route: policies[(WFS_POLICY if route.startswith("wfs-") else OGC_POLICY).setting] for route in required_routes(metadata)}


def run_identity(directory, metadata, server):
    """What ties a receipt to one run: its nonce, the measured container and the harness commit."""
    runtime = load(directory, runtime_name(server))
    service = "qgis-server" if server == "qgis" else server
    nonce, container, commit = metadata.get("run_nonce"), runtime["containers"][service], runtime["geobench_commit"]
    if not NONCE.fullmatch(nonce or "") or not container or not commit:
        raise ValueError(f"The run does not record its nonce, {server} container or harness commit")
    return {"run_nonce": nonce, "container_id": container, "geobench_commit": commit}


def page_offsets(scenarios, environment):
    audit = importlib.import_module("response-shape-audit")
    return {name: audit.page_offset(name, environment) for name in scenarios}


def request_paths(metadata, server):
    """The path and query that the run must request for each route."""
    audit = importlib.import_module("response-shape-audit")
    offsets = metadata["tests"].get("pagination", {}).get("page_offsets", {})
    if "pagination" not in metadata["tests"]:
        offsets = {DEFAULT_ROUTE[1]: audit.PAGE_OFFSETS[DEFAULT_ROUTE[1]]}
    paths = {}
    for route in required_routes(metadata):
        suite, scenario = route.split("/")
        offset = offsets[scenario] if suite == "pagination" else None
        paths[route] = audit.point_request(audit.ServerConfig(server, ""), suite, scenario, offset)["url"]
    return paths


def check_receipt(directory, metadata, server, name):
    receipt = load(directory, name)
    if (receipt["routes"], receipt["requests_per_route"]) != (required_routes(metadata), required_requests(metadata)):
        raise ValueError(f"The {name} receipt does not cover every measured request")
    for key, value in run_identity(directory, metadata, server).items():
        if receipt.get(key) != value:
            raise ValueError(f"The {name} receipt belongs to another run ({key})")
    sent = {route: urllib.parse.urlsplit(url) for route, url in receipt["urls"].items()}
    if any(url.scheme != "http" or url.hostname not in ("localhost", "127.0.0.1") or "@" in url.netloc for url in sent.values()):
        raise ValueError(f"The {name} receipt names another host")
    if {route: f"{url.path}?{url.query}" for route, url in sent.items()} != request_paths(metadata, server):
        raise ValueError(f"The {name} receipt holds other request URLs")
    return receipt


def counted_routes(policies, returned_totals):
    """Map each route to whether its responses held a total, which then needs a source count of its own."""
    counted = {}
    for route, policy in policies.items():
        returned = policy == "Exact" or (returned_totals or {}).get(route)
        if type(returned) is not bool:
            raise ValueError(f"The table total probe does not record whether {route} returned a total")
        counted[route] = returned
    return counted


def check_probe(directory, metadata):
    receipt = check_receipt(directory, metadata, "honua", PROBE_RECEIPT)
    if receipt["honua_image_id"] != load(directory, RUNTIME)["services"]["honua"]["image_id"]:
        raise ValueError("The table total probe ran on another Honua image")
    policies = route_policies(directory, metadata)
    if receipt["count_policies"] != policies:
        raise ValueError("The table total probe ran with another count policy")
    log = (Path(directory) / PROBE_LOG).read_bytes()
    if receipt["log_sha256"] != hashlib.sha256(log).hexdigest():
        raise ValueError("The table total probe log does not match its receipt")
    validate_total_probe(log.decode("utf-8"), metadata["run_nonce"],
                         counted_routes(policies, receipt.get("returned_totals")), required_requests(metadata))


def verify(directory, metadata, *, honua_only=False):
    """Replay the receipts of one run. Return None when Honua does not take part.

    honua_only leaves out the receipts of the matching requests to the other
    servers, which may not exist while the run is still in progress.
    """
    servers = metadata.get("servers", ["honua"])
    if "honua" not in servers:
        return None
    if not needs_probe(metadata):
        return {"tier": NOT_APPLICABLE, "reason": None}
    try:
        reused, policies = container_setting(directory, metadata), container_policies(directory, metadata)
        if reused:
            return {"tier": CACHE_ASSISTED, "reason": REMEMBERED_TOTALS_REASON, "count_policies": policies}
        check_probe(directory, metadata)
        for server in servers:
            if server != "honua" and not honua_only:
                check_receipt(directory, metadata, server, requests_name(server))
    except FileNotFoundError as exc:
        return {"tier": UNVERIFIED, "reason": f"Missing evidence that Honua reused no table total ({Path(exc.filename).name})"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"tier": UNVERIFIED, "reason": f"No valid evidence that Honua reused no table total: {exc}"}
    return {"tier": "baseline", "reason": None, "count_policies": policies}


def contradiction(found, metadata):
    """Why the replayed evidence does not support the tier that the run declares, or None."""
    if found is None:
        return None
    if found["tier"] == UNVERIFIED:
        return found["reason"]
    declared = {entry.get("cache_tier") for test, entry in (metadata.get("tests") or {}).items() if test not in NO_TOTAL_TRACKS}
    if declared and (found["tier"] == CACHE_ASSISTED) != (CACHE_ASSISTED in declared):
        return f"the evidence shows {found['tier']} but the rows declare {', '.join(sorted(map(str, declared)))}"
    return None


def check_resume(directory, reuse, environment):
    """Refuse to add to results that were measured with another or an unproven setting."""
    directory = Path(directory)
    if not any(directory.glob("honua-*-run[0-9]*.json")):
        return None
    metadata = load(directory, "benchmark-metadata.json")
    tuning = metadata["server_tuning"]["honua"]
    recorded = tuning.get("reuse_table_totals")
    if recorded is not reuse:
        raise ValueError(f"These Honua results were recorded with table total reuse {recorded}, not {reuse}. Use a fresh result directory")
    for key, value in requested_policies(environment).items():
        if tuning.get(key) != value:
            raise ValueError(f"These Honua results were recorded with {key} {tuning.get(key)}, not {value}. Use a fresh result directory")
    found = verify(directory, metadata, honua_only=True)
    if found["tier"] not in {CACHE_ASSISTED if reuse else "baseline", NOT_APPLICABLE}:
        raise ValueError(f"These Honua results cannot be resumed. {found['reason']}")
    return load(directory, RUNTIME)["services"]["honua"]["image_id"]


def run(*args, **options):
    return subprocess.check_output(args, text=True, **options).strip()


def request_urls(metadata, server):
    base = importlib.import_module("response-shape-audit").server_config(server).base_url
    return {route: base + path for route, path in request_paths(metadata, server).items()}


def fetch(url):
    # The timed WFS and OGC requests also ask for an uncompressed body.
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity", "Accept": "application/geo+json, application/json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        body = json.load(response)
        if response.status != 200 or not isinstance(body, dict) or not body.get("features"):
            raise ValueError(f"No features in the response from {url}")
        return body


def returned_total(body, policy, url):
    """Whether the response holds an exact total. An omitting policy may still return one."""
    totals = [body.get(name) for name in ("numberMatched", "totalFeatures")]
    if policy == "Exact":
        if type(totals[0]) is not int:
            raise ValueError(f"No exact total in the response from {url}")
        return True
    held = [total for total in totals if total not in (None, "unknown")]
    if any(type(total) is not int for total in held):
        raise ValueError(f"No exact total in the response from {url}")
    return bool(held)


def write_receipt(directory, metadata, server, name, urls, **details):
    receipt = {"routes": list(urls), "requests_per_route": required_requests(metadata), "urls": urls,
               **run_identity(directory, metadata, server), **details}
    (directory / name).write_text(json.dumps(receipt, indent=2) + "\n")


def match_requests(directory, metadata, server):
    """Send another server the requests that Honua receives in its probe. Nothing is traced."""
    directory = Path(directory)
    if metadata["server_tuning"]["honua"].get("reuse_table_totals") or not needs_probe(metadata):
        return
    urls = request_urls(metadata, server)
    for url in urls.values():
        for _ in range(required_requests(metadata)):
            fetch(url)
    write_receipt(directory, metadata, server, requests_name(server), urls)
    check_receipt(directory, metadata, server, requests_name(server))


@contextmanager
def redacted_trace(output):
    """Yield a path outside the results for the raw log. Only its redacted form reaches output, even after a failure."""
    with tempfile.TemporaryDirectory() as temp:
        raw = Path(temp) / output.name
        try:
            yield raw
        finally:
            if raw.exists():
                output.write_text(redact_probe_log(raw.read_text(encoding="utf-8")), encoding="utf-8")


def probe(directory, metadata, *, resumed_image=None):
    """Trace identical requests for every measured route. Any gap raises."""
    directory = Path(directory)
    image = load(directory, RUNTIME)["services"]["honua"]["image_id"]
    if resumed_image and image != resumed_image:
        raise ValueError("The existing Honua results were measured on another image. Use a fresh result directory")
    if container_setting(directory, metadata) or not needs_probe(metadata):
        return
    policies = route_policies(directory, metadata)
    nonce = run_identity(directory, metadata, "honua")["run_nonce"]
    urls = request_urls(metadata, "honua")
    database = run("docker", "compose", "--profile", "honua", "ps", "-q", "postgis-honua")
    show = ("docker", "exec", database, "psql", "-U", "geobench", "-d", "geobench", "-Atc", "SHOW log_min_duration_statement")
    previous = run(*show)

    def mark(route, number):
        psql(run, database, raise_log(f"'geobench table total probe run {nonce} {route} request {number}'"))

    returned_totals = {}
    with redacted_trace(directory / PROBE_LOG) as raw_log:
        with traced_statements(run, database, raw_log,
                               {"log_min_duration_statement": 0}, {"log_min_duration_statement": f"'{previous}'"}):
            for route, url in urls.items():
                found = set()
                for number in range(1, required_requests(metadata) + 1):
                    mark(route, number)
                    found.add(returned_total(fetch(url), policies[route], url))
                if len(found) != 1:
                    raise ValueError(f"Only some responses of {route} held a total")
                returned_totals[route] = found.pop()
            mark(PROBE_END, 0)
        if run(*show) != previous:
            raise ValueError("Statement logging was not restored after the table total probe")
        # Replay sees only the redacted log, so check everything PostgreSQL ran first.
        validate_total_probe(raw_log.read_text(encoding="utf-8"), nonce, counted_routes(policies, returned_totals), required_requests(metadata))
    write_receipt(directory, metadata, "honua", PROBE_RECEIPT, urls, honua_image_id=image, count_policies=policies,
                  returned_totals=returned_totals,
                  log_sha256=hashlib.sha256((directory / PROBE_LOG).read_bytes()).hexdigest())
    found = verify(directory, metadata, honua_only=True)
    if found["tier"] != "baseline":
        raise ValueError(found["reason"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "match-requests", "check-resume"))
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--server", choices=("geoserver", "qgis"), default="geoserver")
    parser.add_argument("--reuse", choices=("true", "false"), default="false")
    parser.add_argument("--resumed-image", default="")
    args = parser.parse_args()
    try:
        if args.action == "check-resume":
            print(check_resume(args.results_dir, args.reuse == "true", os.environ) or "")
        elif args.action == "match-requests":
            match_requests(args.results_dir, load(args.results_dir, "benchmark-metadata.json"), args.server)
            print("  Matching requests complete")
        else:
            probe(args.results_dir, load(args.results_dir, "benchmark-metadata.json"), resumed_image=args.resumed_image)
            print("  Table total check complete")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: Table total check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
