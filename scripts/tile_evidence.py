"""Replay native tile delivery against the exact seed-42 point fixture."""
import base64
import hashlib
import math
import re
from collections import Counter
from urllib.parse import urlencode

import point_map_evidence as points
from benchmark_config import TILE_CACHE_TIERS
from evidence_json import unique_json
from k6_results import classifies_errors, measured_error_counts, unfinished_requests
from point_map_evidence import MissingSamples, require

REQUEST_ENV = {
    "wmts": {
        "HONUA_WMTS_PATH": "/ogc/services/default/wmts", "HONUA_WMTS_LAYER": "default:bench_points",
        "HONUA_WMTS_TILE_MATRIX_SET": "WebMercatorQuad", "HONUA_WMTS_TILE_MATRIX_PREFIX": "",
        "GEOSERVER_WMTS_LAYER": "geobench:bench_points", "GEOSERVER_WMTS_TILE_MATRIX_SET": "EPSG:900913",
    },
    "mvt-tiles": {
        "HONUA_MVT_MODE": "vectortileserver", "HONUA_SERVICE_NAME": "default",
        "GEOSERVER_MVT_LAYER": "geobench:bench_points", "GEOSERVER_MVT_MODE": "tms",
        "MVT_ACCEPT_ENCODING": "gzip, br",
    },
}
TRACKS = frozenset(REQUEST_ENV)
WMTS = {"z0": (0, 0), "z1": (1, 0), "z2": (0, 1)}
CITIES = ("nyc", "paris", "tokyo", "saopaulo", "sydney")
Z14 = ((-73.963441, 40.752956), (2.330699, 48.82681), (139.684563, 35.705878),
       (-46.637044, -23.551846), (151.220142, -33.881505))
MVT_ACCEPT = "application/vnd.mapbox-vector-tile, application/x-protobuf"
MVT_TYPES = {"application/vnd.mapbox-vector-tile", "application/x-protobuf",
             "application/protobuf", "application/octet-stream"}
SAMPLE = re.compile(r"TILE_SAMPLE ([A-Za-z0-9+/=]+) ([a-f0-9]{64})(?: ([A-Za-z0-9+/=]+))?")
MAX_BODY = 8 * 1024**2
TILE_SETTINGS = {"Limits__Tiles__MaxTileSize": "8388608", "TileOptions__TileBuffer": "108"}
# Sampled measured requests on each tile level that must be cache hits before a
# warm tier is accepted. Warmup misses fill the cache and do not count.
CACHE_HIT_SHARE = 0.9
_verified = set()


def tile_settings(entries):
    """Extract just the two tile controls from the running Honua container."""
    allowed = {key.casefold(): key for key in TILE_SETTINGS}
    result = {}
    for entry in entries:
        key, _, value = entry.partition("=")
        key = allowed.get(key.casefold().replace(":", "__"))
        if key:
            require(key not in result and value.isascii() and value.isdecimal(), f"ambiguous tile setting {key}")
            result[key] = value
    return result


def tile_env(track, env):
    """Only record the k6 flags that affect this workload, never arbitrary environment variables."""
    prefix = "WMTS" if track == "wmts" else "MVT"
    keys = [f"{prefix}_{name}" for name in ("SCENARIOS", "WARMUP", "DURATION", "VUS")]
    return {key: env.get(key, "") for key in (*keys, *REQUEST_ENV[track])}


def products(track, level):
    """Map iteration order to XYZ tiles, independent of the JavaScript request builder."""
    z = int(level[1:])
    if track == "wmts":
        return {level: (z, *WMTS[level])}
    require(track == "mvt-tiles" and z in (4, 8, 12, 14), "unknown tile level")
    n = 2**z
    result = {}
    for city, (lon, lat) in zip(CITIES, Z14 if z == 14 else points.HOTSPOTS, strict=True):
        x = math.floor(n * (lon + 180) / 360)
        y = math.floor(n * (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2)
        result[f"{level}_{city}"] = (z, x, y)
    return result


def route(server, track, tile):
    z, x, y = tile
    honua = server == "honua"
    if track == "wmts":
        path = "/ogc/services/default/wmts" if honua else "/geoserver/gwc/service/wmts"
        return path + "?" + urlencode({
            "SERVICE": "WMTS", "VERSION": "1.0.0", "REQUEST": "GetTile",
            "LAYER": "default:bench_points" if honua else "geobench:bench_points",
            "STYLE": "default" if honua else "",
            "TILEMATRIXSET": "WebMercatorQuad" if honua else "EPSG:900913",
            "TILEMATRIX": str(z) if honua else f"EPSG:900913:{z}",
            "TILECOL": x, "TILEROW": y, "FORMAT": "image/png",
        })
    if honua:
        return f"/rest/services/default/VectorTileServer/tile/{z}/{y}/{x}.pbf"
    return ("/geoserver/gwc/service/tms/1.0.0/geobench%3Abench_points@EPSG%3A900913@pbf/"
            f"{z}/{x}/{2**z - 1 - y}.pbf")


def wmts_centers(tile):
    z, x, y = tile
    half_world = math.pi * 6378137
    side = 2 * half_world / 2**z
    left, top = x * side - half_world, half_world - y * side
    return points.centers((left, top - side, left + side, top), "EPSG:3857", "")


def verify_wmts(body, tile):
    require(points.check_pixels(body, *wmts_centers(tile)), "empty fixture for WMTS tile")


def count(metrics, key):
    value = metrics.get(key, {}).get("count")
    require(type(value) in (int, float) and math.isfinite(value) and value > 0 and int(value) == value,
            f"missing or invalid count for {key}")
    return int(value)


def require_true_samples(metrics, key, total, limits):
    """Require a k6 rate over all samples whose true samples lie within the limits."""
    metric = metrics.get(key, {})
    true, false = metric.get("passes"), metric.get("fails")
    rates = [metric[k] for k in ("value", "rate") if k in metric]
    require(type(true) in (int, float) and type(false) in (int, float) and limits[0] <= true <= limits[1]
            and true + false == total and rates and all(type(r) in (int, float) and r == true / total for r in rates),
            f"incomplete or failed tile samples for {key}")


def request_outcomes(metrics, tag=""):
    """Return the completed requests, the explicit errors among them and the requests that never completed.

    An explicit error raises the error rate once. It fails one to three checks, and
    HTTP itself did not fail when an exception report came with status 200.
    """
    completed, errors, unfinished = count(metrics, "http_reqs" + tag), 0, 0
    if classifies_errors(metrics):
        unfinished = unfinished_requests(metrics, tag)
        errors = measured_error_counts(metrics, tag)["errors"] - unfinished
    require_true_samples(metrics, "errors" + tag, completed, (errors, errors))
    require_true_samples(metrics, "http_req_failed" + tag, completed, (0, errors))
    return completed, errors, unfinished


def check_request_cycle(metrics, cycle, completed, unfinished):
    """Require each location of a level to have its share of the requests that started, less those that never completed."""
    runs, partial = divmod(completed + unfinished, len(cycle))
    found = {product: count(metrics, "http_reqs{tile_case:" + product + "}") for product in cycle}
    for index, product in enumerate(cycle):
        require(0 <= runs + (index < partial) - found[product] <= unfinished, f"unbalanced MVT request cycle for {product}")
    require(sum(found.values()) == completed, "MVT request cycle differs from its level")


def expected_samples(track, levels, metrics):
    """Account for every measured request, the warmup and every sampled location."""
    expected = {}
    total, errors, unfinished = request_outcomes(metrics)
    require_true_samples(metrics, "checks", total * 3, (3 * (total - errors), 3 * total - errors))
    accounted = warmup = count(metrics, "http_reqs{phase:warmup}")
    for level in levels:
        completed, _, interrupted = request_outcomes(metrics, "{tile_level:" + level + "}")
        accounted += completed
        unfinished -= interrupted
        cycle = products(track, level)
        if track == "mvt-tiles":
            check_request_cycle(metrics, cycle, completed, interrupted)
        expected.update({product: (level, index, tile) for index, (product, tile) in enumerate(cycle.items())})
    # An interrupted warmup iteration never reaches its later levels.
    require(levels and (warmup % len(levels) == 0 or unfinished > 0) and
            warmup >= len(levels) * (len(CITIES) if track == "mvt-tiles" else 1),
            "incomplete tile warmup cycle")
    require(expected and accounted == total, "tile request totals differ from the measured levels and warmup")
    require({k for k in metrics if k.startswith("http_reqs{tile_case:")} ==
            ({"http_reqs{tile_case:" + p + "}" for p in expected} if track == "mvt-tiles" else set()),
            "unexpected tile case metric")
    return expected


def samples(log):
    limit = 4 * ((MAX_BODY + 2) // 3) + 4096
    with log.open() as stream:
        while line := stream.readline(limit + 1):
            require(len(line) <= limit, f"{log}: oversized tile evidence line")
            if "TILE_SAMPLE " not in line:
                continue
            if line.lstrip().startswith("{"):
                match = SAMPLE.fullmatch(points.log_message(line, "TILE_SAMPLE "))
            else:
                match = SAMPLE.search(line)
                require(match and line[match.end():].strip() in ("", '" source=console'),
                        f"{log}: malformed tile log suffix")
            require(match and line.count("TILE_SAMPLE ") == 1, f"{log}: malformed tile sample")
            header = unique_json(base64.b64decode(match[1], validate=True), "tile header")
            body = None
            if match[3]:
                body = base64.b64decode(match[3], validate=True)
                require(0 < len(body) <= MAX_BODY and hashlib.sha256(body).hexdigest() == match[2],
                        f"{log}: invalid tile body or digest")
            yield header, body, match[2]


def cache_hit(header):
    """Recognize a cached response from GeoWebCache, Cache-Status, X-Cache or Age."""
    return (header["gwc"].strip().upper() == "HIT" or bool(header.get("age"))
            or re.search(r"(?<![a-z])hit(?![a-z])", header.get("cache", ""), re.IGNORECASE) is not None)


def cache_miss(header):
    """Recognize an explicit signal that a cache did not supply the response."""
    return not cache_hit(header) and (
        header["gwc"].strip().upper() == "MISS"
        or re.search(r"(?<![a-z])(?:miss|bypass|fwd=[a-z-]+)(?![a-z])", header.get("cache", ""), re.IGNORECASE) is not None)


def cache_tier_problem(tier, headers, levels):
    """Explain why sampled headers do not support a declared tier, or return None.

    render_per_request needs an explicit miss on every measured sample. A server
    that sends no cache header supports only no_hit_observed.
    """
    require(tier in TILE_CACHE_TIERS, f"unknown tile cache tier {tier}")
    if tier != "warm_tile_cache":
        hits = sorted({h["product"] for h in headers if cache_hit(h)})
        if hits:
            return f"declared {tier} but sampled cache hits on {', '.join(hits)}"
    for level in levels:
        measured = [h for h in headers if h["scenario"] != "warmup" and h["product"].split("_")[0] == level]
        seen = [cache_hit(h) for h in measured]
        if not seen:
            return f"no measured cache sample for {level}"
        if tier == "warm_tile_cache" and sum(seen) < CACHE_HIT_SHARE * len(seen):
            return f"declared {tier} but {sum(seen)} of {len(seen)} measured samples on {level} were cache hits"
        if tier == "render_per_request" and not all(map(cache_miss, measured)):
            return f"declared {tier} but samples on {level} carry no explicit cache miss"
    return None


def log_supports_tier(log, server, track, tier, levels):
    """Check a declared tier against one k6 log. Missing or malformed evidence does not support it."""
    try:
        headers = [header for header, _, _ in samples(log)]
        return (all(h["server"] == server and h["track"] == track for h in headers)
                and cache_tier_problem(tier, headers, levels) is None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def verify(log, server, track, job, receipt, summary, *, tier=None):
    port = {"honua": 8081, "geoserver": 8082}[server]
    endpoint = f"http://{receipt['sut_host']}:{port}"
    require(receipt["endpoint"] == endpoint and receipt.get("tile_env") == tile_env(track, job["env"]),
            f"{log}: tile endpoint or generator flags differ from plan")
    expected = expected_samples(track, job["scenarios"], summary["metrics"])
    mvt = track == "mvt-tiles"
    observed = {}
    headers = []
    for header, body, digest in samples(log):
        headers.append(header)
        product = header["product"]
        warmup = header["scenario"] == "warmup"
        require(product in expected and (product, warmup) not in observed,
                f"{log}: unexpected or duplicate tile sample {product}")
        require(warmup == (body is not None), f"{log}: missing or misplaced tile body {product}")
        level, index, tile = expected[product]
        url = endpoint + route(server, track, tile)
        plan = {
            "server": server, "track": track, "product": product,
            "scenario": "warmup" if warmup else level + ("_mvt" if mvt else "_tile"), "iteration": index,
            "request_sha256": hashlib.sha256(url.encode()).hexdigest(),
            "accept": MVT_ACCEPT if mvt else "", "accept_encoding": "gzip, br" if mvt else "",
        }
        require(type(header.get("iteration")) is int and all(header.get(k) == v for k, v in plan.items()),
                f"{log}: {product} sampled tile request differs from plan")
        mime = header["content_type"].split(";", 1)[0].strip().lower()
        require(mime in (MVT_TYPES if mvt else {"image/png"})
                and header["content_encoding"].lower() in ("", "identity", "br", "gzip")
                and all(isinstance(value, str) for value in (header["gwc"], header.get("cache", ""), header.get("age", ""))),
                f"{log}: invalid tile response headers")
        observed[product, warmup] = digest
        if not warmup:
            continue
        # Repeated deliveries have stable bytes. Retain only hashes of bodies
        # that passed inspection, after checking each new log and request.
        key = (server, track, tile, digest)
        if key in _verified:
            continue
        try:
            if mvt:
                from mvt_evidence import verify_mvt

                verify_mvt(body, server, tile)
            else:
                verify_wmts(body, tile)
        except ValueError as exc:
            raise ValueError(f"{log}: {product}: {exc}") from exc
        if len(_verified) >= 1024:
            _verified.clear()
        _verified.add(key)
    for product in expected:
        require(len({observed[key] for key in ((product, True), (product, False)) if key in observed}) < 2,
                f"{log}: changed measured tile sample {product}")
    absent = {warmup: Counter(level for product, (level, _, _) in expected.items() if (product, warmup) not in observed)
              for warmup in (True, False)}
    if tier is not None:
        sampled = {expected[product][0] for product, warmup in observed if not warmup}
        problem = cache_tier_problem(tier, headers, [level for level in job["scenarios"] if level in sampled])
        require(problem is None, f"{log}: {problem}")
    if any(absent.values()):
        raise MissingSamples(log, absent[False], warmup=absent[True])
