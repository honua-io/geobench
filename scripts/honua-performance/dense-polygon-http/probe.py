"""Replay dense polygons through two HTTP servers against a private PostGIS database."""

import hashlib
import json
import os
import runpy
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TILE = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "tiles-outbox/http-tiles.py")
)
TILE["CASES"]["tile_polygons"] = (1000, "Polygon")
EXPECTED_SHA256 = "b1a1622ec9977b796e04e25a38987935aafbe01ac9d986c59818e080096eb717"
ARMS = ("serial", "grouped")
COUNTERS = ("calls", "total_exec_time", "temp_blks_read", "temp_blks_written")
BLOCKS = 6
CLIENTS = 2


def stats(db):
    sql = "SELECT " + ",".join(f"coalesce(sum({field}),0)" for field in COUNTERS)
    sql += """ FROM pg_stat_statements WHERE ltrim(query) ILIKE 'SELECT ST_AsMVT(tile,%'
               OR ltrim(query) ILIKE 'WITH projected AS MATERIALIZED (%'"""
    output = subprocess.check_output(
        [
            "docker",
            "exec",
            db,
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "geobench",
            "-d",
            "geobench",
            "-c",
            sql,
        ],
        text=True,
    )
    return dict(zip(COUNTERS, map(float, output.strip().split("|")), strict=True))


def fetch(url, gate=None):
    if gate is not None:
        gate.wait(timeout=30)
    start = time.perf_counter()
    status, mime, body = TILE["request"](url)
    finish = time.perf_counter()
    digest = hashlib.sha256(body).hexdigest()
    if (status, mime, digest) != (
        200,
        "application/vnd.mapbox-vector-tile",
        EXPECTED_SHA256,
    ):
        raise ValueError(
            f"Unexpected tile: HTTP {status} {mime}, {len(body)} bytes, sha256={digest}"
        )
    return start, finish, body


def warm(url):
    ready = urllib.parse.urljoin(url, "/healthz/ready")
    for _ in range(150):
        try:
            if TILE["request"](ready)[0] == 200:
                break
        except (urllib.error.URLError, ConnectionError):
            pass
        time.sleep(1)
    else:
        raise TimeoutError(f"Server did not become ready: {ready}")
    _, _, body = fetch(url)
    ids, vertices, keys = TILE["decode"](body)
    if ids != list(range(1, 1001)) or vertices != 4000 or keys != ["objectid"]:
        raise ValueError("Unexpected IDs, vertices or properties in decoded warm-up")
    return {
        "status": 200,
        "bytes": len(body),
        "sha256": EXPECTED_SHA256,
        "features": len(ids),
        "vertices": vertices,
        "keys": keys,
    }


def measure(base, candidate, db, out):
    layer_id = json.loads((out / "layers.json").read_text())["tile_polygons"]
    path = f"/ogc/tiles/collections/{layer_id}/tiles/WebMercatorQuad/14/8192/8192?f=mvt"
    urls = dict(zip(ARMS, (base + path, candidate + path), strict=True))
    responses = {arm: warm(url) for arm, url in urls.items()}
    (out / "responses.json").write_text(json.dumps(responses, indent=2) + "\n")
    with (
        ThreadPoolExecutor(max_workers=CLIENTS) as pool,
        (out / "waves.jsonl").open("x") as log,
    ):
        for block in range(1, BLOCKS + 1):
            for arm in ARMS if block % 2 else ARMS[::-1]:
                before = stats(db)
                gate = threading.Barrier(CLIENTS)
                jobs = [pool.submit(fetch, urls[arm], gate) for _ in range(CLIENTS)]
                observations = [job.result() for job in jobs]
                after = stats(db)
                delta = {key: after[key] - value for key, value in before.items()}
                if delta["calls"] != CLIENTS * (4 if arm == "serial" else 3):
                    raise ValueError(f"{arm}: unexpected tile SQL calls: {delta}")
                starts, ends, _ = zip(*observations, strict=True)
                if max(starts) >= min(ends):
                    raise ValueError(f"{arm}: the two HTTP requests did not overlap")
                row = {
                    "block": block,
                    "arm": arm,
                    "latency_ms": [
                        round((e - s) * 1000, 3)
                        for s, e in zip(starts, ends, strict=True)
                    ],
                    "wave_ms": round((max(ends) - min(starts)) * 1000, 3),
                    **delta,
                }
                print(json.dumps(row), file=log, flush=True)
                print(
                    f"{block}/{BLOCKS} {arm} median {statistics.median(row['latency_ms']):.1f} ms",
                    flush=True,
                )


if __name__ == "__main__":
    if sys.argv[1] == "publish":
        ids = TILE["layers"](
            sys.argv[2],
            os.environ.get("HONUA_ADMIN_PASSWORD", "GeoBench-Admin-Key-2026!"),
        )
        (Path(sys.argv[3]) / "layers.json").write_text(json.dumps(ids) + "\n")
    elif sys.argv[1] == "measure":
        measure(*sys.argv[2:5], Path(sys.argv[5]))
    else:
        raise SystemExit("Expected publish or measure")
