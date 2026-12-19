"""Compare direct WMS GetMap on GeoBench's source raster with a fixed grayscale stretch."""

import argparse
import hashlib
import importlib
import io
import ipaddress
import math
import socket
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from generator_ssh import generator_host_config
from wms_raster_generator import Generator

replay = importlib.import_module("replay-raster-products")
# Concurrent Web Mercator renders can exhaust the smaller heap used for WCS.
GS_SETTINGS = {**replay.GS_SETTINGS, "EXTRA_JAVA_OPTS": "-Xms2g -Xmx2g -XX:+UseG1GC"}
SOURCE_SHA256 = "24d00dc13718585a3daf3a9df97eeca48c935ad274b03cfe056f8bc10876878b"
RADIUS = 6378137
# Timed windows avoid modulo discontinuities. The extra control exercises an abrupt edge.
WINDOWS = {
    "native256": ((-61.1, 18.3, -48.3, 31.1), "CRS:84", 256),
    "zoom256": ((-60, 25, -55, 30), "CRS:84", 256),
    "native512": ((-120, 4.4, -94.4, 30), "CRS:84", 512),
    "reduce256": ((-120, 4.4, -94.4, 30), "CRS:84", 256),
    "mercator256": ((-80, 47.2, -67.2, 60), "EPSG:3857", 256),
}
PRODUCTS = tuple(WINDOWS)
WINDOWS["edge_control"] = ((-40, 25, -35, 30), "CRS:84", 256)
LAYERS = {
    "honua": ("/ogc/services/default/wms", "default:bench_raster"),
    "geoserver": ("/geoserver/wms", "geobench:bench_raster"),
}


def moving_offsets(repeat, clients, attempts, levels=(1, 4)):
    first = (len(levels) * (repeat - 1) + levels.index(clients)) * attempts + 1
    return range(first, first + attempts)


def extent(product, offset=0):
    bbox, crs, _ = WINDOWS[product]
    if offset:
        # A deterministic low-discrepancy sequence inside the same smooth part of the ramp.
        dx = -3.5 * ((offset * 0.618033988749895) % 1)
        dy = 2 * ((offset * 0.414213562373095) % 1)
        bbox = tuple(v + (dy if i % 2 else dx) for i, v in enumerate(bbox))
    if crs == "CRS:84":
        return bbox
    return tuple(RADIUS * (math.asinh(math.tan(math.radians(v))) if i % 2 else math.radians(v))
                 for i, v in enumerate(bbox))


def route(arm, product, offset=0):
    path, layer = LAYERS[arm]
    _, crs, size = WINDOWS[product]
    params = {
        "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "LAYERS": layer, "STYLES": "",
        "FORMAT": "image/png", "WIDTH": size, "HEIGHT": size, "CRS": crs, "TRANSPARENT": "true",
        "BBOX": ",".join(map(str, extent(product, offset))),
    }
    if arm == "geoserver":
        params["INTERPOLATIONS"] = "bilinear"
    return path + "?" + urlencode(params)


def expected_gray(product, offset=0):
    import numpy as np

    # Independent of either rendered image. Sample the fixture at output pixel centers.
    _, crs, size = WINDOWS[product]
    west, south, east, north = extent(product, offset)
    fraction = (np.arange(size) + 0.5) / size
    x = west + fraction * (east - west)
    y = north - fraction * (north - south)
    if crs == "EPSG:3857":
        x = np.degrees(x / RADIUS)
        y = np.degrees(np.arctan(np.sinh(y / RADIUS)))
    col = (x + 180) / 0.05 - 0.5
    row = (90 - y) / 0.05 - 0.5
    # Apply the generator's modulo *before* interpolating across a wraparound edge.
    row = row[:, None]
    base = np.floor(row) + np.floor(col)
    dx, dy = col % 1, row % 1
    values = ((base % 2047) * (1 - dx) * (1 - dy)
              + ((base + 1) % 2047) * (dx * (1 - dy) + dy * (1 - dx))
              + ((base + 2) % 2047) * dx * dy)
    return np.rint(values * (255 / 2046)).astype(np.int16)


def audit_png(body, product, offset=0):
    import numpy as np
    from PIL import Image

    size = WINDOWS[product][2]
    # Pillow can decode the pixels of a truncated response without the PNG
    # terminator. Do not record that response as a successful map.
    if not body.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        raise ValueError("incomplete or invalid PNG")
    with Image.open(io.BytesIO(body)) as image:
        if image.format != "PNG" or image.size != (size, size):
            raise ValueError("incorrect image format or dimensions")
        rgba = np.asarray(image.convert("RGBA"))
    gray = rgba[:, :, 0]
    if not np.all(rgba[:, :, :3] == gray[:, :, None]):
        raise ValueError("expected grayscale")
    error = np.abs(gray - expected_gray(product, offset))
    return {"nonopaque_pixels": int(np.count_nonzero(rgba[:, :, 3] != 255)),
            "max_error": int(error.max()), "mean_error": float(error.mean()),
            "min_gray": int(gray.min()), "max_gray": int(gray.max())}


def check_pixels(metrics):
    if metrics["nonopaque_pixels"]:
        raise ValueError("unexpected transparency")
    if metrics["max_error"] > 2 or metrics["min_gray"] == metrics["max_gray"]:
        raise ValueError("unexpected grayscale values")


def audit(bases, directory, block=None):
    block = block or replay.block
    proofs = {}
    for product in WINDOWS:
        failures = []
        arms = {}
        for arm, base in bases.items():
            path = route(arm, product)
            row, = block(base, path, 1, 1, 0, accept="image/png")
            body = row["body"]
            proof = arms[arm] = {"route": path, "status": row["status"], "bytes": len(body),
                                 "sha256": hashlib.sha256(body).hexdigest()}
            (directory / f"{product}-{arm}.png").write_bytes(body)
            try:
                if row["error"] or row["status"] != 200:
                    raise ValueError(row["error"] or f"HTTP {row['status']}")
                proof.update(audit_png(body, product))
                check_pixels(proof)
            except (OSError, ValueError) as exc:
                failures.append(f"{arm} {exc}")
        proofs[product] = {"verdict": "Not comparable" if failures else "Comparable",
                           "reason": ", ".join(failures), "arms": arms}
    return proofs


class MovingBodies:
    """Keep distinct successful PNGs in first-seen attempts.csv.gz order."""

    def __init__(self, directory):
        self.path = directory / "moving-bodies.bin"
        self.path.touch(exist_ok=False)
        self.seen = set()

    def append(self, bodies):
        # The ledger already supplies lengths and SHA-256s. No per-image files,
        # extra generator traffic or writes inside the timed block.
        with self.path.open("ab") as archive:
            for digest, body in bodies.items():
                if digest not in self.seen:
                    archive.write(body)
                    self.seen.add(digest)


def validate(rows, proof, product=None, offsets=(), failed_bodies=None, *, moving_bodies=None):
    successes = {}
    for row in rows:
        body = row.pop("body")
        row["sha256"] = hashlib.sha256(body).hexdigest()
        if row["status"] != 200:
            row["error"] = row["error"] or f"HTTP {row['status']}"
        if not row["error"] and offsets and row["phase"] == "measure":
            try:
                check_pixels(audit_png(body, product, offsets[row["request"] - 1]))
            except (ValueError, OSError) as exc:
                row["error"] = str(exc) or type(exc).__name__
            else:
                if moving_bodies is not None:
                    successes[row["sha256"]] = body
        elif not row["error"] and row["sha256"] != proof["sha256"]:
            row["error"] = "body differs from verified PNG"
        if row["error"] and failed_bodies is not None:
            # Persist failures only after timing the entire block. An exception may
            # disclose server details, so keep this directory private.
            failed_bodies.mkdir(mode=0o700, exist_ok=True)
            target = failed_bodies / (row["sha256"] + ".body")
            if not target.exists():
                target.write_bytes(body)
    if moving_bodies is not None:
        moving_bodies.append(successes)


def check_origins(bases, snapshot, sut_host=None):
    if sut_host:
        ip = ipaddress.IPv4Address(sut_host)
        if not ip.is_private or ip.is_loopback or ip.is_unspecified:
            raise ValueError("Use the SUT's private IPv4 address for WMS")
        # Verify this address belongs to the current machine before targeting it.
        with socket.socket() as sock:
            sock.bind((sut_host, 0))
    for arm, base in bases.items():
        url = urlsplit(base)
        if (url.scheme != "http" or url.hostname not in ("localhost", "127.0.0.1")
                or url.username is not None or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError(f"{arm} requires a loopback HTTP origin")
        ports = subprocess.check_output(["docker", "port", snapshot[arm]["container_id"], "8080/tcp"], text=True)
        mappings = ports.splitlines()
        if sut_host and f"0.0.0.0:{url.port}" in mappings:
            continue
        if f"127.0.0.1:{url.port}" not in mappings:
            raise ValueError(f"{arm} origin does not match this Compose project's loopback port")
        if sut_host and f"{sut_host}:{url.port}" not in mappings:
            raise ValueError(f"{arm} has no matching private Docker port")


def check_memory_logs(snapshot, since):
    # A managed heap failure may not kill the container or fail an HTTP request.
    errors = []
    markers = (b"OutOfMemoryError", b"OutOfMemoryException", b"Out of memory.")
    overlap = max(map(len, markers)) - 1
    for arm in LAYERS:
        args = ["docker", "logs", "--since", since, snapshot[arm]["container_id"]]
        tail = b""
        failed = False
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            while chunk := process.stdout.read(256 * 1024):
                # Keep boundary-spanning markers detectable and drain even after a match.
                if not failed:
                    block = tail + chunk
                    failed = any(marker in block for marker in markers)
                    tail = block[-overlap:]
            if status := process.wait():
                raise subprocess.CalledProcessError(status, args)
        if failed:
            errors.append(f"{arm} logged a memory failure during replay")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--project", required=True, help="Disposable Docker Compose project name")
    parser.add_argument("--moving", action="store_true", help="Pan to a unique bbox on each measured request")
    parser.add_argument("--clients", nargs="+", type=int, default=[1, 4])
    parser.add_argument("--generator-host", help="SSH alias for an independent Linux generator")
    parser.add_argument("--sut-host", help="SUT private IPv4 address reachable from the generator")
    parser.add_argument("--generator-cpus", type=int, choices=(4, 8))
    parser.add_argument("--preflight-only", action="store_true", help="Audit every product without timing")
    parser.add_argument("--retain-failed-bodies", action="store_true",
                        help="Save failed responses privately under failed-bodies/<SHA256>.body")
    parser.add_argument("--repeats", type=int, default=4)
    parser.add_argument("--attempts", type=int, default=32)
    parser.add_argument("--warm-per-client", type=int, default=2)
    for arm in LAYERS:
        parser.add_argument(f"--{arm}", required=True)
    args = parser.parse_args()
    if args.repeats < 2 or args.repeats % 2 or args.attempts < 4 or args.warm_per_client < 1:
        parser.error("Even repeats, positive warm-up and at least four attempts are required.")
    if sorted(set(args.clients)) != args.clients or any(c < 1 or args.attempts % c for c in args.clients):
        parser.error("Use distinct increasing client counts, each dividing the attempts per block.")
    remote = (args.generator_host, args.sut_host, args.generator_cpus)
    if any(remote) and not all(remote):
        parser.error("Use --generator-host, --sut-host and --generator-cpus together.")
    if hashlib.sha256(args.source.read_bytes()).hexdigest() != SOURCE_SHA256:
        parser.error("Use the same pinned, stripe-free GeoBench fixture as publish-raster.sql")
    bases = {arm: getattr(args, arm) for arm in LAYERS}
    names = {arm: f"{args.project}-{arm}-1" for arm in LAYERS}
    names.update({arm + "-db": f"{args.project}-postgis-{arm}-1" for arm in LAYERS})
    before = replay.resource_snapshot(names)
    check_origins(bases, before, args.sut_host)
    generator = None
    block = replay.block
    if all(remote):
        generator = Generator(generator_host_config(*remote), replay)
        block = generator.block
        bases = {arm: f"http://{args.sut_host}:{urlsplit(url).port}" for arm, url in bases.items()}
    errors = replay.resource_errors(before, geoserver_settings=GS_SETTINGS)
    if errors:
        raise RuntimeError(errors)
    args.output.mkdir(parents=True, exist_ok=False)
    start = datetime.now(UTC).isoformat()
    proofs = audit(bases, args.output, block)
    replay.write_json(args.output / "oracles.json", proofs)
    metadata = generator.metadata if generator else {"mode": "local"}
    replay.write_json(args.output / "generator.json", metadata)
    if args.preflight_only:
        return 0 if all(proof["verdict"] == "Comparable" for proof in proofs.values()) else 1
    blocks = []
    failed_bodies = args.output / "failed-bodies" if args.retain_failed_bodies else None
    moving_bodies = MovingBodies(args.output) if args.moving else None
    for repeat, clients, product, arm in replay.order(args.repeats, products=PRODUCTS, levels=args.clients):
        if proofs[product]["verdict"] != "Comparable":
            continue
        labels = {"repeat": repeat, "clients": clients, "product": product, "arm": arm}
        proof = proofs[product]["arms"][arm]
        offsets = moving_offsets(repeat, clients, args.attempts, args.clients) if args.moving else ()
        routes = [route(arm, product, k) for k in offsets] if offsets else None
        rows = block(bases[arm], proof["route"], clients, args.attempts, args.warm_per_client,
                     accept="image/png", measured_routes=routes)
        validate(rows, proof, product, offsets, failed_bodies, moving_bodies=moving_bodies)
        blocks.append({**labels, "offsets": list(offsets), **replay.block_metrics(rows)})
        replay.append_attempts(args.output / "attempts.csv.gz", labels, rows)
        replay.write_json(args.output / "blocks.json", blocks)
        print(repeat, clients, product, arm, blocks[-1]["passed"], flush=True)
    after = replay.resource_snapshot(names)
    errors = replay.resource_errors(after, geoserver_settings=GS_SETTINGS)
    errors.extend(check_memory_logs(after, start))
    if before != after:
        errors.append("container lifecycle, identity, resources or configuration changed")
    summary = {"schema": 1, "started_utc": start, "finished_utc": datetime.now(UTC).isoformat(),
               "geobench_commit": subprocess.check_output(
                   ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, text=True).strip(),
               "geobench_dirty": bool(subprocess.check_output(
                   ["git", "status", "--porcelain", "--untracked-files=no"], cwd=Path(__file__).parent)),
               "source_sha256": SOURCE_SHA256, "bases": bases, "moving": args.moving,
               "generator": metadata, "clients": args.clients, "edge_control": proofs["edge_control"]["verdict"],
               "shared_replay_sha256": hashlib.sha256(Path(replay.__file__).read_bytes()).hexdigest(),
               "replay_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               "repetitions": args.repeats, "attempts_per_block": args.attempts, "warm_per_client": args.warm_per_client,
               "resources_before": before, "resources_after": after, "resource_errors": errors,
               "cells": replay.summarize(blocks, proofs, errors, args.repeats, args.attempts,
                                         products=PRODUCTS, levels=args.clients)}
    replay.write_json(args.output / "summary.json", summary)
    return 0 if (summary["edge_control"] == "Comparable"
                 and all(cell["qualified"] for cell in summary["cells"])) else 1


if __name__ == "__main__":
    raise SystemExit(main())
