#!/usr/bin/env python3
"""Verify and replay the GeoBench nearest-neighbor ImageServer exports against two Honua images."""
import argparse
import hashlib
import math
import sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import rasterio
from experiment import write_json
from replay_http import run_pairs

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from raster_evidence import decoded_raster_pixels, raster_shape
from raster_source_evidence import aligned_bbox, aligned_source, output_size

SHAPES = ("medium", "hd512", "native256")


def export_path(name):
    size = output_size(name)
    params = {"bbox": aligned_bbox(name), "bboxSR": 4326, "imageSR": 4326, "size": f"{size},{size}",
              "interpolation": "RSP_NearestNeighbor", "format": "tiff", "f": "image"}
    return f"/rest/services/default/ImageServer/exportImage?{urlencode(params)}"


def check_product(src, name, body):
    source = aligned_source(src, name)
    size = output_size(name)
    header = raster_shape(body)
    if (source["status"] != "aligned" or not source["valid_pixels"] or header["image_format"] != "tiff"
            or header["dimensions"] != {"width": size, "height": size}):
        raise ValueError(f"{name}: expected an aligned {size}x{size} numeric GeoTIFF")
    decoded = decoded_raster_pixels(body, header["dimensions"], "tiff")
    if (decoded["status"] != "decoded" or decoded["crs"] != "EPSG:4326" or len(decoded["bands"]) != 1
            or any(not math.isclose(a, b, abs_tol=5e-9, rel_tol=0)
                   for a, b in zip(source["transform"], decoded["transform"], strict=True))):
        raise ValueError(f"{name}: output grid differs from the native source window")
    band = decoded["bands"][0]
    if (any(band[key] != value for key, value in source["band"].items()) or band["nodata"] != src.nodata
            or band["invalid_pixels"] != size * size - source["valid_pixels"]):
        raise ValueError(f"{name}: output samples or mask differ from the source")
    return {"tiff_sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), "source": source, "decoded": decoded}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("baseline", "candidate", "db"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--clients", type=int, default=2)
    parser.add_argument("--cycles", type=int, default=12)
    parser.add_argument("--pairs", type=int, default=3)
    args = parser.parse_args()
    if min(args.clients, args.cycles, args.pairs) < 1:
        parser.error("clients, cycles and pairs must be positive")
    args.output.mkdir(parents=True, exist_ok=True)
    args.shapes = list(SHAPES)
    paths = {name: export_path(name) for name in SHAPES}
    oracle = {}
    with rasterio.open(args.source, driver="GTiff") as src:
        if src.crs.to_epsg() != 4326 or src.count != 1:
            raise ValueError("expected the single-band EPSG:4326 GeoBench fixture")
        for arm in ("baseline", "candidate"):
            products = {}
            for name, path in paths.items():
                with urlopen(getattr(args, arm).rstrip("/") + path, timeout=60) as res:
                    if res.status != 200 or res.headers.get_content_type() != "image/tiff":
                        raise ValueError(f"{arm}/{name}: expected HTTP 200 image/tiff")
                    products[name] = check_product(src, name, res.read())
            oracle[arm] = products
    if oracle["baseline"] != oracle["candidate"]:
        raise ValueError("Baseline and candidate delivered different exports")
    receipt = {"source_sha256": hashlib.sha256(args.source.read_bytes()).hexdigest(), "paths": paths, **oracle}
    write_json(args.output / "oracle.json", receipt)
    run_pairs(args, lambda base: paths, {s: v["tiff_sha256"] for s, v in oracle["baseline"].items()}, ("selection", "export"))


if __name__ == "__main__":
    main()
