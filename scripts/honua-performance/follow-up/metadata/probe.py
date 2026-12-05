"""Time serial public pages against the generated seed and check every response."""

import gzip
import http.client
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_cases(out):
    cache = out / "cases.json"
    if not cache.exists():
        oracle = HERE.parent.parent / "http-read" / "verify-pages.py"
        spec = importlib.util.spec_from_file_location("verify_pages", oracle)
        verify = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verify)
        rows = verify.fixture(Path(os.environ["PERF_SEED"]), False)
        cases = {}
        for key, box, attr, offset in verify.cases():
            if key in ("equality", "prefix", "bbox-5-0"):
                url, matches, _ = verify.make_query("/ogc/features/collections/1/items", rows, box, attr, offset)
                cases[key.split("-")[0]] = (url, matches[:100], len(matches))
        cache.write_text(json.dumps(cases))
    return json.loads(cache.read_text())


def check_page(data, rows, total):
    assert data["numberReturned"] == 100 and data["type"] == "FeatureCollection"
    assert [int(f["id"]) for f in data["features"]] == [key for key, _ in rows]
    for feature, (_, (name, category, _, x, y)) in zip(data["features"], rows, strict=True):
        assert feature["geometry"] == {"type": "Point", "coordinates": [x, y]}
        assert feature["properties"]["feature_name"] == name and feature["properties"]["category"] == category
    if "numberMatched" in data:
        assert data["numberMatched"] == total


def sample(out, label):
    if not __debug__:
        raise ValueError("Response checks require Python assertions")
    cases = load_cases(out)
    connection = http.client.HTTPConnection("localhost", int(os.environ["HONUA_PORT"]), timeout=10)
    keys = ("equality", "prefix", "bbox") if label == "warmup" else [label[:-1]]
    records = []
    try:
        for key in keys:
            path, rows, size = cases[key]
            for i in range(12 if label == "warmup" else 49):
                start = time.perf_counter_ns()
                connection.request("GET", path, headers={"Accept-Encoding": "gzip"})
                response = connection.getresponse()
                payload = response.read()
                elapsed = (time.perf_counter_ns() - start) / 1e6
                assert response.status == 200, response.status
                if response.getheader("Content-Encoding") == "gzip":
                    payload = gzip.decompress(payload)
                check_page(json.loads(payload), rows, size)
                records.append({"key": key, "reuse": i > 0, "ms": elapsed})
    finally:
        connection.close()
    (out / (label + ".json")).write_text(json.dumps(records))


if __name__ == "__main__":
    sample(Path(sys.argv[1]), sys.argv[2])
