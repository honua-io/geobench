"""Exercise interleaved GeoServer raster windows and verify every response. Diagnostic only."""

import argparse
import hashlib
import http.client
import importlib
import json
import math
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from raster_evidence import decoded_raster_pixels
from raster_source_evidence import aligned_bbox, aligned_source, output_size
from wcs_request import coverage_url

wms = importlib.import_module("replay-wms-raster")


def requests(track):
    # Keep the deterministic 600-to-256 decimation issue separate from intermittent errors.
    if track == "wms":
        return {f"{name}@{offset}": wms.route("geoserver", name, offset)
                for name, offset in (("mercator256", 0), ("reduce256", 1830), ("mercator256", 2432))}
    return {name: coverage_url("/geoserver/wcs", "geoserver", "geobench:bench_raster", aligned_bbox(name),
                               output_size(name), output_size(name), "image/tiff",
                               scale_factor=128 if name == "small" else None)
            for name in ("small", "medium", "native256", "source16", "source384", "hd512")}


def product_at(products, i, clients):
    return products[(i // clients + i % clients) % len(products)]


def expected_media(product):
    return "image/png" if "@" in product else "image/tiff"


def capture(path, urls, port, clients, count):
    path.mkdir(parents=True)
    (path / "requests.json").write_text(json.dumps(urls, indent=2))
    products = tuple(urls)
    lock = threading.Lock()
    ready = threading.Barrier(clients)
    start = time.monotonic()

    def fetch(conn, client, i, product):
        try:
            conn.request("GET", urls[product])
            response = conn.getresponse()
            body = response.read()
            status, mime = response.status, response.getheader("Content-Type")
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            body, status, mime = repr(exc).encode(), -1, "exception"
        digest = hashlib.sha256(body).hexdigest()
        with lock:
            dest = path / f"{digest}.body"
            if not dest.exists():
                dest.write_bytes(body)
            row = [client, i, time.monotonic() - start, product, status, mime, digest, len(body)]
            events.write(json.dumps(row) + "\n")
        return status, (mime or "").partition(";")[0].strip().lower()

    def run(client):
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=15)) as conn:
            ready.wait(timeout=30)
            for i in range(client, count, clients):
                fetch(conn, client, i, product_at(products, i, clients))

    with (path / "events.ndjson").open("x") as events:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as conn:
            for product in products:
                status, media = fetch(conn, -1, -1, product)
                if status != 200 or media != expected_media(product):
                    raise ValueError(f"Preflight failed for {product} ({status}, {media}). See {path}")
        with ThreadPoolExecutor(clients) as pool:
            list(pool.map(run, range(clients)))


def check_body(product, body, status, mime, sources):
    media = (mime or "").partition(";")[0].strip().lower()
    if status != 200 or media != expected_media(product):
        return "http_or_content_type"
    if "@" in product:
        name, offset = product.split("@")
        try:
            wms.check_pixels(wms.audit_png(body, name, int(offset)))
        except (ValueError, OSError, SyntaxError) as exc:
            return f"png: {exc}"
        return None
    ref = sources[product]
    size = ref["output_size"]
    pixels = decoded_raster_pixels(body, {"width": size, "height": size}, "tiff")
    if pixels["status"] != "decoded":
        return f"tiff: {pixels['status']}"
    if pixels["crs"] != "EPSG:4326" or not all(
        math.isclose(a, b, rel_tol=0, abs_tol=5e-9)
        for a, b in zip(ref["transform"], pixels["transform"], strict=True)
    ):
        return "grid"
    if len(pixels["bands"]) != 1 or any(pixels["bands"][0].get(k) != v for k, v in ref["band"].items()):
        return "samples_or_mask"
    return None


def verify(path, urls, clients, count, sources):
    products = tuple(urls)
    positions = list(range(clients))
    preflight = []
    results = {}
    failures = Counter()
    with (path / "events.ndjson").open() as events:
        for line in events:
            client, i, elapsed, product, status, mime, digest, size = json.loads(line)
            if (type(client) is not int or type(i) is not int or type(size) is not int
                    or not math.isfinite(elapsed) or elapsed < 0 or not re.fullmatch("[0-9a-f]{64}", digest)):
                raise ValueError("Malformed event")
            if len(preflight) < len(products):
                if (client, i, product) != (-1, -1, products[len(preflight)]):
                    raise ValueError("Unexpected preflight")
                preflight.append(product)
            else:
                if (not 0 <= client < clients or i != positions[client] or i >= count
                        or product != product_at(products, i, clients)):
                    raise ValueError("Unexpected request order, product or client")
                positions[client] += clients
            # A valid body for one request can still be incorrect for another.
            key = product, status, mime, digest, size
            if key not in results:
                body = (path / f"{digest}.body").read_bytes()
                if hashlib.sha256(body).hexdigest() != digest or len(body) != size:
                    raise ValueError("Body digest or length differs from event")
                results[key] = check_body(product, body, status, mime, sources)
            if error := results[key]:
                phase = "preflight" if i == -1 else "load"
                failures[f"{phase} {product} {status} {error}"] += 1
    if tuple(preflight) != products or min(positions) < count:
        raise ValueError("Incomplete probe")
    return {"clients": clients, "count": count, "preflight": len(products),
            "failed": failures.total(), "failures": dict(failures)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--track", choices=("wms", "wcs"), required=True)
    parser.add_argument("--clients", type=int, choices=range(1, 17), default=16)
    parser.add_argument("--count", type=int)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--port", type=int, help="GeoServer on loopback, writing a fresh directory")
    mode.add_argument("--replay", action="store_true", help="verify saved bodies without contacting a server")
    parser.add_argument("--urls", type=Path, help="request manifest for an older captured probe")
    args = parser.parse_args()
    count = args.count if args.count is not None else (8192 if args.track == "wms" else 16384)
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("expected a port between 1 and 65535")
    if count < args.clients or (args.urls and not args.replay):
        parser.error("require at least one request per client and use --urls only with --replay")
    if hashlib.sha256(args.source.read_bytes()).hexdigest() != wms.SOURCE_SHA256:
        parser.error("expected the pinned bench_raster.tif")
    urls = requests(args.track)
    sources = {}
    if args.track == "wcs":
        import rasterio
        with rasterio.open(args.source) as src:
            sources = {name: aligned_source(src, name) for name in urls}
    else:
        # Fail before issuing requests if the pixel verifier is unavailable.
        importlib.import_module("PIL.Image")
        importlib.import_module("numpy")
    if args.replay:
        manifest = json.loads((args.urls or args.directory / "requests.json").read_text())
        if list(manifest.items()) != list(urls.items()):
            parser.error("saved request sequence differs from the prescribed probe")
    else:
        capture(args.directory, urls, args.port, args.clients, count)
    report = verify(args.directory, urls, args.clients, count, sources)
    print(json.dumps(report, indent=2))
    return int(report["failed"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
