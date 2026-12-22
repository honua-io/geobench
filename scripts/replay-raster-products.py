"""Count-based, closed-loop comparison of four source-verified HTTP raster products."""

import argparse
import csv
import gzip
import hashlib
import http.client
import importlib
import io
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter_ns
from urllib.parse import parse_qs, urlsplit

from geoserver_admin import credentials
from geoserver_logging import (
    geoserver_logging,
    require_geoserver_logging,
    require_geoserver_logging_env,
)
from geoserver_runtime import runtime_jars
from honua_runtime import coreclr_mapped, oci_labels
from raster_evidence import decoded_raster_pixels, raster_shape
from raster_source_evidence import audited_shape_entries, compare_raster_evidence

PRODUCTS = ("wcs/medium", "wcs/native256", "cog-export/hd512", "cog-export/native256")
ARMS = ("honua", "geoserver")
HONUA_SETTINGS = {
    "Cache__ResponseCachingEnabled": "false",
    "Limits__Connections__MaxConcurrentQueries": "6",
    "Limits__Connections__MaxConnectionPoolSize": "6",
    "Limits__Connections__MinConnectionPoolSize": "3",
    "Limits__Connections__AnonymousPressureAdmissionEnabled": "false",
    "Limits__Connections__AdaptiveConcurrencyEnabled": "false",
}
GS_SETTINGS = {
    "MALLOC_ARENA_MAX": "2", "MALLOC_TRIM_THRESHOLD_": "131072",
    "EXTRA_JAVA_OPTS": "-Xms256m -Xmx768m -XX:+UseG1GC -XX:MaxDirectMemorySize=128m",
}


def order(repetitions, products=PRODUCTS, arms=ARMS, levels=(1, 4)):
    for repeat in range(repetitions):
        for clients in (levels if repeat % 2 == 0 else reversed(levels)):
            for offset in range(len(products)):
                index = (repeat + offset) % len(products)
                arm_order = arms if (repeat + levels.index(clients) + index) % 2 == 0 else arms[::-1]
                for arm in arm_order:
                    yield repeat + 1, clients, products[index], arm


def resource_snapshot(names):
    records = json.loads(subprocess.check_output(["docker", "inspect", *names.values()]))
    result = {}
    for (role, _), record in zip(names.items(), records, strict=True):
        settings = HONUA_SETTINGS if role == "honua" else GS_SETTINGS if role == "geoserver" else {}
        env = dict(item.split("=", 1) for item in record["Config"]["Env"] if "=" in item)
        result[role] = {
            "container_id": record["Id"], "image_id": record["Image"],
            "image": record["Config"]["Image"], "state": record["State"]["Status"],
            "oom_killed": record["State"]["OOMKilled"], "restarts": record["RestartCount"],
            "cpu_nanos": record["HostConfig"]["NanoCpus"], "memory_bytes": record["HostConfig"]["Memory"],
            "settings": {key: env.get(key) for key in settings},
            "cpuset": record["HostConfig"].get("CpusetCpus"),
        }
        if role == "geoserver":
            require_geoserver_logging_env(record["Config"]["Env"])
            # Bind admin reads to the inspected local service, never the workload URL.
            ports = {int(binding["HostPort"]) for binding in record["NetworkSettings"]["Ports"].get("8080/tcp") or []
                     if binding["HostIp"] in ("0.0.0.0", "127.0.0.1")}
            if len(ports) != 1 or not 1 <= next(iter(ports)) <= 65535:
                raise ValueError("missing or ambiguous GeoServer IPv4 port")
            result[role]["logging"] = geoserver_logging(f"http://127.0.0.1:{ports.pop()}", **credentials())
            jars = runtime_jars(record["Id"], record["Config"]["Image"], pinned_only=True)
            if jars is not None:
                result[role]["jar_sha256"] = jars
        if role.endswith("-db"):
            result[role]["postgres_options"] = record["Config"]["Cmd"]
        if role == "honua":
            result[role]["source_revision"] = env.get("HONUA_GIT_SHA") or (
                record["Config"].get("Labels") or {}).get("org.opencontainers.image.revision")
    if "honua" in result:
        honua = result["honua"]
        image = json.loads(subprocess.check_output(["docker", "image", "inspect", honua["image_id"]]))[0]
        honua["oci_labels"] = oci_labels(image, honua=True)
        honua["coreclr_mapped"] = coreclr_mapped(
            honua["container_id"], result["honua-db"]["image_id"], honua["oci_labels"])
    return result


def resource_errors(snapshot, *, geoserver_settings=GS_SETTINGS):
    errors = []
    for role, item in snapshot.items():
        if (item["cpu_nanos"], item["memory_bytes"]) != (4_000_000_000, 4 * 1024**3):
            errors.append(f"{role} resource budget")
        if item["state"] != "running" or item["oom_killed"] or item["restarts"]:
            errors.append(f"{role} unavailable, restarted or OOM")
    for suffix in ("", "-db"):
        if snapshot["honua" + suffix].get("cpuset") != snapshot["geoserver" + suffix].get("cpuset"):
            errors.append(f"different CPU affinity for {suffix or 'application'}")
    if snapshot["honua-db"]["image_id"] != snapshot["geoserver-db"]["image_id"]:
        errors.append("different database images")
    if snapshot["honua-db"]["postgres_options"] != snapshot["geoserver-db"]["postgres_options"]:
        errors.append("different database process options")
    if snapshot["honua"]["settings"] != HONUA_SETTINGS or snapshot["geoserver"]["settings"] != geoserver_settings:
        errors.append("unexpected app settings")
    try:
        require_geoserver_logging(snapshot["geoserver"].get("logging"))
    except ValueError as error:
        errors.append(str(error))
    return errors


def audit(args, *, arm_servers=None, products=PRODUCTS):
    arm_servers = arm_servers or {arm: arm for arm in ARMS}
    env = {
        **os.environ,
        "RASTER_WINDOW_MODE": "aligned", "GEOBENCH_RASTER_PATH": str(args.source.resolve()),
        "WCS_SCENARIOS": ",".join(p.split("/")[1] for p in products if p.startswith("wcs/")),
        "COG_EXPORT_SCENARIOS": ",".join(p.split("/")[1] for p in products if p.startswith("cog-export/")),
        "COG_EXPORT_FORMAT": "tiff", "HONUA_WCS_FORMAT": "image/tiff", "WCS_FORMAT": "GeoTIFF",
        "HONUA_SERVICE_NAME": "default", "HONUA_IMAGESERVER_ID": "default",
        "HONUA_WCS_PATH": "/ogc/services/default/wcs", "HONUA_WCS_COVERAGE": "coverage_0",
        "GEOSERVER_WCS_COVERAGE": "geobench:bench_raster",
    }
    entries = {}
    with tempfile.TemporaryDirectory() as directory:
        for arm, server in arm_servers.items():
            path = Path(directory) / f"{arm}.json"
            subprocess.run([sys.executable, str(Path(__file__).with_name("response-shape-audit.py")),
                            "--explicit-wcs-nearest", "--server", server, "--tests", "wcs", "cog-export", "--output", str(path)], env={**env, f"{server.upper()}_URL": getattr(args, arm)}, check=True)
            entries[arm] = {f"{item['suite']}/{item['request']}": item
                            for item in audited_shape_entries(json.loads(path.read_text()), server)}
    proofs = {}
    for product in products:
        pair = [entries[arm][product] for arm in arm_servers]
        verdict, reason = compare_raster_evidence(pair)
        proofs[product] = {"verdict": verdict, "reason": reason, "arms": {}}
        for arm, entry in zip(arm_servers, pair, strict=True):
            url = urlsplit(entry["url"])
            source = entry.get("aligned_source", {})
            proof = {key: entry.get(key) for key in (
                "protocol", "status", "sha256", "bytes", "dimensions", "decoded_pixels",
                "source_window_status", "source_sha256", "raster_header_valid",
            )}
            proof.update(route=f"{url.path}?{url.query}", source=source)
            proofs[product]["arms"][arm] = proof
            band = ((proof.get("decoded_pixels") or {}).get("bands") or [{}])[0]
            if proof["source_sha256"] != args.source_sha256 or band.get("nodata") != 0:
                proofs[product].update(verdict="Not comparable", reason="Wrong source digest or NoData")
            if entry["protocol"] == "wcs" and not parse_qs(url.query).get("INTERPOLATION"):
                proofs[product].update(verdict="Not comparable", reason="WCS nearest interpolation absent")
            if (entry["protocol"] == "imageserver" and
                    parse_qs(url.query).get("interpolation") != ["RSP_NearestNeighbor"]):
                proofs[product].update(verdict="Not comparable", reason="ImageServer nearest interpolation absent")
    return proofs


def get(conn, route, index, worker, phase, *, first_body_byte=False, accept="image/tiff"):
    status, headers_at, first_body_at, error, body = 0, None, None, "", b""
    start = perf_counter_ns()
    try:
        conn.request("GET", route, headers={"Accept-Encoding": "identity", "Accept": accept})
        response = conn.getresponse()
        headers_at = perf_counter_ns()
        status = response.status
        if first_body_byte and response.length != 0 and status not in (204, 304) and response.peek(1):
            first_body_at = perf_counter_ns()
        body = response.read()
    except (OSError, http.client.HTTPException) as exc:
        error = type(exc).__name__
        if isinstance(exc, http.client.IncompleteRead):
            body = exc.partial
        conn.close()
    end = perf_counter_ns()
    row = {"worker": worker, "request": index, "phase": phase, "status": status, "error": error,
           "start_ns": start, "end_ns": end, "headers_ns": headers_at - start if headers_at else None,
           "total_ns": end - start, "bytes": len(body), "body": body}
    if first_body_byte:
        row["first_body_byte_ns"] = first_body_at - start if first_body_at is not None else None
    return row


def block(base, route, clients, attempts, warm, before_measure=None, *, first_body_byte=False, accept="image/tiff",
          measured_routes=None):
    if measured_routes is not None and len(measured_routes) != attempts:
        raise ValueError("One route is required per measured request.")
    parsed = urlsplit(base)
    if parsed.scheme != "http":
        raise ValueError("This replay requires HTTP.")
    barrier = threading.Barrier(clients, action=before_measure)
    options = {"first_body_byte": True} if first_body_byte else {}
    if accept != "image/tiff":
        options["accept"] = accept

    def worker(number):
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=20)
        try:
            rows = [get(conn, route, n + 1, number, "warm", **options) for n in range(warm)]
            barrier.wait()
            for n in range(number, attempts, clients):
                path = route if measured_routes is None else measured_routes[n]
                rows.append(get(conn, path, n + 1, number, "measure", **options))
            return rows
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=clients) as pool:
        return [row for group in pool.map(worker, range(clients)) for row in group]


def validate(rows, proof):
    # Hash/decode after timing the complete block. Encodings may legitimately differ.
    valid = {proof["sha256"]: True}
    for row in rows:
        body = row.pop("body")
        digest = hashlib.sha256(body).hexdigest()
        row["sha256"] = digest
        if row["error"] or row["status"] != 200:
            row["error"] = row["error"] or f"HTTP {row['status']}"
        else:
            if digest not in valid:
                shape = raster_shape(body)
                dimensions = shape["dimensions"]
                valid[digest] = (shape["image_format"] == "tiff" and dimensions == proof["dimensions"] and
                                 decoded_raster_pixels(body, dimensions, "tiff") == proof["decoded_pixels"])
            if not valid[digest]:
                row["error"] = "product differs from verified response"


def percentile(values, fraction=0.95):
    return sorted(values)[math.ceil(fraction * len(values)) - 1] if values else None


def block_metrics(rows):
    timed = [row for row in rows if row["phase"] == "measure"]
    passed = [row for row in timed if not row["error"]]
    duration = (max(row["end_ns"] for row in timed) - min(row["start_ns"] for row in timed)) / 1e9
    warm = [row for row in rows if row["phase"] == "warm"]
    return {"attempted": len(timed), "passed": len(passed), "errors": dict(Counter(r["error"] for r in timed if r["error"])),
            "warm_attempted": len(warm), "warm_passed": sum(not row["error"] for row in warm),
            "wall_s": duration, "attempts_s": len(timed) / duration, "passed_s": len(passed) / duration,
            "passed_bytes": sum(row["bytes"] for row in passed),
            "p95_ms": percentile([row["total_ns"] / 1e6 for row in passed]),
            "headers_p95_ms": percentile([row["headers_ns"] / 1e6 for row in passed])}


def summarize(blocks, proofs, errors, repeats, attempts, *, products=PRODUCTS, arms=ARMS, levels=(1, 4)):
    output = []
    for product in products:
        for clients in levels:
            group = [b for b in blocks if (b["product"], b["clients"]) == (product, clients)]
            cell = {"product": product, "clients": clients, "arms": {}}
            reasons = list(errors)
            if proofs[product]["verdict"] != "Comparable":
                reasons.append(proofs[product]["reason"])
            for arm in arms:
                rows = [b for b in group if b["arm"] == arm]
                if {b["repeat"] for b in rows} != set(range(1, repeats + 1)) or len(rows) != repeats:
                    reasons.append(f"{arm} incomplete repeat coverage")
                if any(b["attempted"] != attempts or b["passed"] != attempts or b["warm_passed"] != b["warm_attempted"] for b in rows):
                    reasons.append(f"{arm} failed requests")
                arm_stats = {key: sum(row[key] for row in rows) for key in ("attempted", "passed", "warm_attempted", "warm_passed")}
                for key in ("p95_ms", "headers_p95_ms", "passed_s"):
                    values = [b[key] for b in rows if b[key] is not None]
                    if values:
                        arm_stats[key] = {"min": min(values), "median": statistics.median(values), "max": max(values)}
                cell["arms"][arm] = arm_stats
            cell["qualified"] = not reasons
            cell["withheld_reasons"] = reasons
            if not reasons:
                pairs = {r: {b["arm"]: b for b in group if b["repeat"] == r} for r in range(1, repeats + 1)}
                for key in ("p95_ms", "headers_p95_ms", "passed_s"):
                    ratios = [p[arms[0]][key] / p[arms[1]][key] for p in pairs.values()]
                    cell[f"paired_{arms[0]}_over_{arms[1]}_{key}"] = ratios
            output.append(cell)
    return output


def write_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n")


def append_attempts(path, labels, rows):
    contents = io.StringIO()
    writer = csv.DictWriter(contents, fieldnames=[*labels, *rows[0]])
    if not path.exists():
        writer.writeheader()
    block_start = min(row["start_ns"] for row in rows)
    for row in rows:
        writer.writerow({**labels, **row, "start_ns": row["start_ns"] - block_start,
                         "end_ns": row["end_ns"] - block_start})
    with path.open("ab") as output:
        output.write(gzip.compress(contents.getvalue().encode(), mtime=0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--honua-revision", required=True)
    parser.add_argument("--honua-image-id", required=True)
    parser.add_argument("--geoserver-image-id", required=True)
    parser.add_argument("--repeats", type=int, default=4)
    parser.add_argument("--attempts", type=int, default=32)
    parser.add_argument("--warm-per-client", type=int, default=2)
    for arm in ARMS:
        parser.add_argument(f"--{arm}", required=True)
        parser.add_argument(f"--{arm}-container", required=True)
        parser.add_argument(f"--{arm}-db", required=True)
    args = parser.parse_args()
    if args.repeats < 2 or args.repeats % 2 or args.attempts < 4 or args.attempts % 4 or args.warm_per_client < 1:
        parser.error("Even repeats, positive warm-up and attempts divisible by four are required.")
    args.output.mkdir(parents=True, exist_ok=False)
    names = {"honua": args.honua_container, "geoserver": args.geoserver_container,
             "honua-db": args.honua_db, "geoserver-db": args.geoserver_db}
    before = resource_snapshot(names)
    errors = resource_errors(before)
    if before["honua"]["image_id"] != args.honua_image_id or before["geoserver"]["image_id"] != args.geoserver_image_id:
        errors.append("unexpected application image")
    if before["honua"]["source_revision"] != args.honua_revision:
        errors.append("Honua revision differs from the running image")
    if errors:
        raise RuntimeError(errors)
    pool = importlib.import_module("run-feature-campaign").geoserver_store(
        args.geoserver, os.environ.get("GS_PASS", "geoserver")
    )
    pool = {key: pool[key] for key in ("min connections", "max connections", "preparedStatements")}
    proofs = audit(args)
    write_json(args.output / "oracles.json", proofs)
    blocks = []
    start = datetime.now(UTC).isoformat()
    for repeat, clients, product, arm in order(args.repeats):
        if proofs[product]["verdict"] != "Comparable":
            continue
        labels = {"repeat": repeat, "clients": clients, "product": product, "arm": arm}
        proof = proofs[product]["arms"][arm]
        rows = block(getattr(args, arm), proof["route"], clients, args.attempts, args.warm_per_client)
        validate(rows, proof)
        blocks.append({**labels, **block_metrics(rows)})
        append_attempts(args.output / "attempts.csv.gz", labels, rows)
        write_json(args.output / "blocks.json", blocks)
        print(repeat, clients, product, arm, blocks[-1]["passed"], flush=True)
    after = resource_snapshot(names)
    errors = resource_errors(after)
    if before != after:
        errors.append("container lifecycle, identity, resources or configuration changed")
    summary = {"schema": 1, "started_utc": start, "finished_utc": datetime.now(UTC).isoformat(),
               "honua_revision": args.honua_revision, "source_sha256": args.source_sha256,
               "harness_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, text=True).strip(),
               "replay_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               "client": {"python": platform.python_version(), "machine": platform.machine()},
               "repetitions": args.repeats, "attempts_per_block": args.attempts, "warm_per_client": args.warm_per_client,
               "resources_before": before, "resources_after": after, "geoserver_store": pool, "resource_errors": errors,
               "cells": summarize(blocks, proofs, errors, args.repeats, args.attempts)}
    write_json(args.output / "summary.json", summary)
    return 0 if all(cell["qualified"] for cell in summary["cells"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
