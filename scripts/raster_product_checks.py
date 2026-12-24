"""Replay disjoint GeoTIFF warmup and measurement windows from raw k6 evidence."""

import hashlib
import json
import math
import re
import runpy
from pathlib import Path

import k6_results
from raster_window import window_counts

REPORT = runpy.run_path(str(Path(__file__).with_name("generate-report.py")))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def raster_errors(raw, requests, metric, tag=""):
    counter = raw[metric + tag]
    numerator, denominator_rest = counter["passes"], counter["fails"]
    message = f"incomplete raster {metric}{tag}"
    require(all(type(v) is int and v >= 0 for v in (numerator, denominator_rest, requests))
            and numerator + denominator_rest == requests > 0, message)
    expected = numerator / requests
    reported = k6_results.rate_value(counter)
    # k6 may serialize a fractional rate one float from the exact count ratio.
    # Zero and all-failed counters must agree exactly. Always use the integer counts.
    require(reported == expected or (
        0 < numerator < requests and reported is not None and 0 < reported < 1
        and reported == math.nextafter(expected, reported)), message)
    return numerator


TIFF_DIGEST_CHECK = "TIFF matches preflight SHA-256"
HTTP_COMPLETE_CHECK = "status 200 or complete HTTP 500 XML"


def raster_delivery(raw, rows, selected, dimensions, *, digest_checked, isolated=None):
    """Rebuild a complete run, including failures omitted from rankable results."""
    metrics = raw["metrics"]
    requests = metrics["http_reqs"]["count"]
    require(type(requests) is int and requests > 0 and requests == metrics["iterations"]["count"],
            "raster iteration count differs from requests")
    checks = raw["root_group"]["checks"]
    required = {"status is 200", "content-type is tiff", "TIFF has requested dimensions"}
    if digest_checked:
        required.add(TIFF_DIGEST_CHECK)
    if isolated is not None:
        required.add(HTTP_COMPLETE_CHECK)
    require(set(checks) == required, "missing or unexpected raster TIFF checks")
    for check in checks.values():
        require(all(type(check[k]) is int and check[k] >= 0 for k in ("passes", "fails"))
                and check["passes"] + check["fails"] == requests, "incomplete raster checks")
    failures = [c["fails"] for c in checks.values()]
    require(raster_errors(metrics, requests * len(checks), "checks") == requests * len(checks) - sum(failures),
            "raster checks differ from aggregate")
    errors = raster_errors(metrics, requests, "errors")
    http_errors = raster_errors(metrics, requests, "http_req_failed")
    require(max(failures) <= errors <= sum(failures) and http_errors <= errors, "inconsistent raster failures")
    require(sorted(row["scenario"] for row in rows) == sorted(selected), "missing or duplicate raster deliveries")
    tags = {"{bbox_size:" + name + "}" for name in selected}
    if isolated is not None:
        require(digest_checked, "isolated products require timed TIFF checks")
        tags.update("{warmup_product:" + name + "}" for name in selected)
    for metric in ("http_reqs", "errors", "http_req_failed"):
        require({k for k in metrics if k.startswith(metric + "{")} == {metric + tag for tag in tags},
                "unexpected raster request tags")
    reasons = []
    if digest_checked and checks[TIFF_DIGEST_CHECK]["fails"]:
        reasons.append(f'{checks[TIFF_DIGEST_CHECK]["fails"]}/{requests} TIFF digest checks failed including warmup')
    completed = isolated is not None and not checks[HTTP_COMPLETE_CHECK]["fails"]
    if completed:
        require(http_errors == checks["status is 200"]["fails"], "unexplained raster HTTP failures")
    elif isolated is not None:
        reasons.append(f'{checks[HTTP_COMPLETE_CHECK]["fails"]}/{requests} incomplete or unexpected HTTP responses')
    http_label = "HTTP 500 XML responses" if completed else "HTTP failures"
    for row in rows:
        name, count = row["scenario"], row["requests"]
        tag = "{bbox_size:" + name + "}"
        require(type(count) is int and count > 0 and metrics["http_reqs" + tag]["count"] == count,
                f"missing requests for {name}")
        failed = raster_errors(metrics, count, "errors", tag)
        http = raster_errors(metrics, count, "http_req_failed", tag)
        require(row["errors"] == failed and row["http_failures"] == http <= failed, "invalid delivery error counts")
        size = dimensions[name]
        require(row["delivered_pixels"] == (count - failed) * size["width"] * size["height"]
                and type(row["delivered_body_bytes"]) is int
                and (row["delivered_body_bytes"] > 0 if failed < count else row["delivered_body_bytes"] == 0),
                f"incomplete raster delivery for {name}")
        for metric in ("duration", "waiting", "receiving"):
            value = metrics["http_req_" + metric + tag]["p(95)"]
            require(type(value) in (int, float) and math.isfinite(value) and value >= 0,
                    f"invalid raster {metric} timing for {name}")
        if failed:
            reasons.append(f"{name} {failed}/{count} response checks failed ({http} {http_label})")
            if isolated is not None:
                isolated.setdefault(name, []).append(reasons[-1])
    warm = requests - sum(r["requests"] for r in rows)
    warm_errors = errors - sum(r["errors"] for r in rows)
    warm_http = http_errors - sum(r["http_failures"] for r in rows)
    require(warm > 0 and 0 <= warm_http <= warm_errors <= warm, "incomplete raster warmup")
    if warm_errors:
        reasons.append(f"warmup {warm_errors}/{warm} response checks failed ({warm_http} {http_label})")
    if isolated is not None:
        for name in selected:
            tag = "{warmup_product:" + name + "}"
            count = metrics["http_reqs" + tag]["count"]
            require(type(count) is int and count > 0, "missing per-product warmup")
            failed = raster_errors(metrics, count, "errors", tag)
            http = raster_errors(metrics, count, "http_req_failed", tag)
            require(http <= failed, "inconsistent product warmup failures")
            warm -= count
            warm_errors -= failed
            warm_http -= http
            if failed:
                isolated.setdefault(name, []).append(
                    f"{name} warmup {failed}/{count} response checks failed ({http} {http_label})")
        require(warm == warm_http == warm_errors == 0, "inconsistent product warmup totals")
    return reasons


def audit_drain(metrics, rows, settings):
    """Match each measured completion to one side of the cutoff, excluding warmup."""
    measured = settings.get("separate_drain", False)
    require(measured is any(k.startswith("raster_drain") for k in metrics),
            "raster drain evidence differs from workload")
    if not measured:
        return
    require(type(settings.get("vus")) is int and settings["vus"] > 0, "missing raster concurrency")
    counters = {"raster_drain_errors": "drained_errors", "raster_drain_body_bytes": "drained_body_bytes",
                "raster_drain_pixels": "drained_pixels"}
    tags = {"{bbox_size:" + row["scenario"] + "}" for row in rows}
    expected = {metric + tag for metric in ("raster_drain", *counters) for tag in tags | {""}}
    require({k for k in metrics if k.startswith("raster_drain")} == expected,
            "missing or unexpected raster drain metrics")
    for row in rows:
        window_counts(row, separate_drain=True, vus=settings["vus"])
        tag = "{bbox_size:" + row["scenario"] + "}"
        require(raster_errors(metrics, row["requests"], "raster_drain", tag) == row["drained_requests"],
                "inconsistent tagged raster drain")
    requests = sum(r["requests"] for r in rows)
    require(raster_errors(metrics, requests, "raster_drain") == sum(r["drained_requests"] for r in rows),
            "inconsistent aggregate raster drain")
    for metric, field in counters.items():
        total = metrics[metric]["count"]
        require(type(total) is int and total == sum(r[field] for r in rows), f"inconsistent aggregate {metric}")


def audit_file(file, server, track, settings, shapes):
    """Reconcile every sample with the preflight product before splitting any failed report."""
    raw = json.loads(file.read_bytes())
    selected = settings["selected_scenarios"]
    rows = REPORT["raster_delivery_rows"](file, track)
    selected_shapes = [e for e in shapes if e["suite"] == track]
    dimensions = {e["request"]: e["dimensions"] for e in selected_shapes}
    require(len(selected_shapes) == len(selected) and dimensions.keys() == set(selected),
            "missing, extra or duplicate raster preflight shapes")
    receipt = json.loads((file.parent / "generators" / file.name).read_bytes())
    checked = "raster_body_sha256" in receipt
    if checked:
        expected = {e["request"]: e["sha256"] for e in selected_shapes}
        require(all(re.fullmatch("[a-f0-9]{64}", digest) for digest in expected.values())
                and expected == receipt["raster_body_sha256"], "TIFF checks differ from preflight")
    isolated = None
    if settings.get("per_product_warmup") is True:
        isolated = {}
        require(settings["window_mode"] == "aligned", "isolated products require aligned windows")
        require((receipt["server"], receipt["suite"], receipt["run"]) == (server, track, 1)
                and receipt["summary_sha256"] == hashlib.sha256(file.read_bytes()).hexdigest(),
                "k6 generator receipt differs from raw evidence")
        drain = settings["timeout_seconds"]
        period = settings["scenario_duration_seconds"] + settings["warmup_duration_seconds"] + 2 * drain
        counter = raw["metrics"]["http_reqs"]
        rate = counter["rate"]
        require(type(rate) in (int, float) and math.isfinite(rate) and rate > 0, "invalid request rate")
        elapsed = counter["count"] / rate
        require(len(selected) * period - drain - 1 <= elapsed <= len(selected) * period + 2,
                f"k6 elapsed {elapsed:.2f}s inconsistent with isolated raster schedule")
    failed = raster_delivery(raw, rows, selected, dimensions, digest_checked=checked, isolated=isolated)
    audit_drain(raw["metrics"], rows, settings)
    # Only a wrong answer stops a classified run. Here every failure still removes its product for both servers.
    fatal = raw["metrics"]["wrong_answers"]["passes"] if k6_results.classifies_errors(raw["metrics"]) else failed
    if isolated is not None:
        # A failed threshold produces k6 status 99. Other non-zero
        # exits can indicate an interrupted generator process.
        require(receipt["k6_status"] == (99 if fatal else 0), "unexpected raster k6 exit status")
    messages = k6_results.integrity_failures(file)
    require(bool(messages) == bool(fatal) and all(m == "missing or failed response checks"
            or m.startswith(("errors=", "http_req_failed=", "wrong answers:", "incomplete outcome counts:",
                          "k6 exited with status 99"))
            for m in messages),
            f"unexplained raster failure in {file}: {messages}")
    return rows, checked, failed, messages, isolated, raw


def isolate(directory, tests, report, shapes):
    """Read paired arms. Return local product failures plus any pair-wide HTTP failures.

    The original report stays invalid if any check failed. Use a private view
    of exact counters for the healthy windows in an otherwise invalid file.
    """
    failures, products, transport, deliveries = {}, {}, [], []
    view = {"results": {}, "raster_delivery": report["raster_delivery"]}
    for server, entries in shapes.items():
        for track, settings in tests.items():
            file = directory / f"{server}-{track}-run1.json"
            rows, _, reasons, messages, isolated, raw = audit_file(file, server, track, settings, entries)
            deliveries.extend(rows)
            require(isolated is not None, "all raster tracks must use the same warmup mode")
            if messages:
                failures[file.name] = messages
            metrics = raw["metrics"]
            if raw["root_group"]["checks"][HTTP_COMPLETE_CHECK]["fails"]:
                transport.extend(f"{server} {track}/{reason}" for reason in reasons)
            seconds = settings["scenario_duration_seconds"]
            parsed = view["results"].setdefault(server, {}).setdefault(track, {})
            for name in settings["selected_scenarios"]:
                if name in isolated:
                    products.setdefault(f"{track}/{name}", []).extend(
                        f"{server} {track}/{reason}" for reason in isolated[name])
                    continue
                tag = "{bbox_size:" + name + "}"
                counter = metrics["http_reqs" + tag]
                result = REPORT["metrics_from_summary"](metrics["http_req_duration" + tag], counter,
                                                        seconds, metrics["errors" + tag])
                require(result and result["error_rate_pct"] == 0, f"missing clean metrics for {name}")
                result.update(REPORT["raster_summary_metrics"](metrics, {"bbox_size": name}, counter["count"], seconds))
                parsed[name] = result
    require(report["invalid_runs"] == failures and report["valid"] is (not failures)
            and (products or not failures), "inconsistent raster failure evidence")
    require(sorted(deliveries, key=lambda row: row["run"]) == report["raster_delivery"],
            "reported raster delivery differs from k6 counters")
    return view, products, transport
