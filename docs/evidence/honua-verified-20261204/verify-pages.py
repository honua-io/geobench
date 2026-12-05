#!/usr/bin/env python3
"""Verify ordered point pages against the seed fixture and fingerprint their full responses."""

import argparse
import gzip
import hashlib
import json
import random
import statistics
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

CITIES = [(-73.98, 40.75), (2.35, 48.86), (139.69, 35.69), (-46.63, -23.55), (151.21, -33.87)]


def fixture(path, clustered):
    rows = []
    with path.open() as stream:
        for line in stream:
            if line.startswith("feature_"):
                name, category, _, _, temperature, *_, point = line.rstrip().split("\t")
                x, y = map(float, point.split("(")[1][:-1].split())
                rows.append((name, category, float(temperature), x, y))
    assert len(rows) == 100000
    if clustered:
        rows.sort(key=lambda r: (r[3], r[4], int(r[0].split("_")[1])))
    return list(enumerate(rows, 1))


def cases():
    park = "category = 'park'"
    attrs = {
        "equality": (park, lambda r: r[1] == "park"),
        "range": ("temperature BETWEEN 5 AND 15", lambda r: 5 <= r[2] <= 15),
        "prefix": (r"feature_name LIKE 'feature\_987%'", lambda r: r[0].startswith("feature_987")),
    }
    for width in (0.1, 5, 30):
        for i, (x, y) in enumerate(CITIES):
            d = width / 2
            box = (x - d, y - d, x + d, y + d)
            yield f"bbox-{width}-{i}", box, None, 0
    yield "empty", (0, 89, 1, 89.9), None, 0
    for name, attribute in attrs.items():
        yield name, None, attribute, 0
    box = (-76.48, 38.25, -71.48, 43.25)
    yield "second-page", box, None, 100
    yield "combined", box, attrs["equality"], 0


def make_query(base, rows, box, attribute, offset):
    params = {"f": "json", "limit": 100}
    if box:
        params["bbox"] = ",".join(f"{v:.4f}" for v in box)
    if attribute:
        params.update({"filter": attribute[0], "filter-lang": "cql2-text"})
    if offset:
        params["offset"] = offset
    matches = [(i, r) for i, r in rows if (
        (not box or box[0] <= r[3] <= box[2] and box[1] <= r[4] <= box[3])
        and (not attribute or attribute[1](r)))]
    return base + "?" + urlencode(params), matches, offset


def fetch(url):
    with urlopen(Request(url, headers={"Accept-Encoding": "gzip"}), timeout=30) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        etag = response.headers["ETag"]
    return json.loads(body), etag


def verify_conditional(url, etag):
    request = Request(url, headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
    try:
        with urlopen(request, timeout=30) as response:
            raise ValueError(f"conditional GET returned {response.status}")
    except HTTPError as error:
        with error:
            assert error.code == 304 and not error.read(), (url, error.code)


def verify_page(data, matches, offset, exact):
    expected = matches[offset:offset + 100]
    features = data["features"]
    assert data["type"] == "FeatureCollection" and data["numberReturned"] == len(expected)
    assert [int(f["id"]) for f in features] == [i for i, _ in expected]
    if exact or "numberMatched" in data:
        assert data["numberMatched"] == len(matches), (data["numberMatched"], len(matches))
    for feature, (_, (name, category, temp, x, y)) in zip(features, expected):
        assert feature["geometry"] == {"type": "Point", "coordinates": [x, y]}, feature["geometry"]
        props = feature["properties"]
        assert (props["feature_name"], props["category"], props["temperature"]) == (name, category, temp)
    links = [link["href"] for link in data["links"] if link["rel"] == "next"]
    assert len(links) == int(offset + 100 < len(matches)), (len(links), len(matches), offset)
    assert data.pop("timeStamp")
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, links


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="OGC items endpoint")
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--clustered-ids", action="store_true")
    parser.add_argument("--exact", action="store_true")
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    rows = fixture(args.fixture, args.clustered_ids)
    queries = {name: make_query(args.url, rows, box, attr, offset) for name, box, attr, offset in cases()}
    output = {}
    for rep in range(args.repeats):
        names = list(queries)
        random.Random(1824 + rep).shuffle(names)
        for name in names:
            url, matches, offset = queries[name]
            start = time.perf_counter()
            data, etag = fetch(url)
            millis = (time.perf_counter() - start) * 1000
            try:
                digest, links = verify_page(data, matches, offset, args.exact)
                if not rep:
                    verify_conditional(url, etag)
                if not rep and links:
                    assert urlsplit(links[0]).netloc == urlsplit(args.url).netloc, links[0]
                    verify_page(fetch(links[0])[0], matches, offset + 100, args.exact)
            except (KeyError, AssertionError) as exc:
                raise ValueError(f"{name} {url} failed verification: {exc}") from exc
            entry = output.setdefault(name, {"matches": len(matches), "sha256": digest, "etag": etag, "elapsed_ms": []})
            assert (digest, etag) == (entry["sha256"], entry["etag"]), name
            entry["elapsed_ms"].append(round(millis, 3))
    for entry in output.values():
        entry["median_ms"] = round(statistics.median(entry["elapsed_ms"]), 3)
    args.output.write_text(json.dumps(output, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()

