#!/usr/bin/env python3
"""Independently compare a WCS export grid and its contents with the source GeoTIFF."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import rasterio
from experiment import SHAPES
from rasterio.crs import CRS
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform_bounds


def digest(values):
    return hashlib.sha256(values.astype(values.dtype.newbyteorder("<"), copy=False).tobytes()).hexdigest()


def compare(src, path, shape):
    output_crs = CRS.from_epsg(3857 if shape == "projected" else 4326)
    bounds = SHAPES[shape]
    if output_crs != src.crs:
        bounds = transform_bounds(src.crs, output_crs, *bounds)
    grid = from_bounds(*bounds, 256, 256)
    with rasterio.open(path) as dataset:
        assert (dataset.width, dataset.height, dataset.count) == (256, 256, 1)
        assert dataset.crs == output_crs and dataset.nodata == src.nodata and dataset.dtypes == src.dtypes
        assert all(abs(a - b) <= 1e-8 * abs(grid.a) for a, b in zip(dataset.transform, grid))
        actual = dataset.read(1)
        mask = dataset.read_masks(1)
        expected = np.zeros((256, 256), dtype=src.dtypes[0])
        reproject(source=rasterio.band(src, 1), destination=expected, src_transform=src.transform,
                  src_crs=src.crs, src_nodata=src.nodata, dst_transform=grid, dst_crs=output_crs,
                  dst_nodata=src.nodata, resampling=Resampling.nearest, ERROR_THRESHOLD=0)
        mismatch = actual != expected
        return {"shape": shape, "width": dataset.width, "height": dataset.height, "bands": dataset.count,
                "dtype": dataset.dtypes[0], "srid": output_crs.to_epsg(), "transform": list(dataset.transform)[:6],
                "nodata": dataset.nodata, "invalid_cells": int((mask == 0).sum()),
                "pixel_mismatches_vs_source": int(mismatch.sum()),
                "mask_mismatches_vs_source": int(((mask == 0) != (expected == src.nodata)).sum()),
                "pixels_sha256": digest(actual), "mask_sha256": digest(mask),
                "source_pixels_sha256": digest(expected), "tiff_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--shapes", nargs="+", choices=tuple(SHAPES), default=tuple(SHAPES))
    args = p.parse_args()
    with rasterio.open(args.source) as src:
        rows = [compare(src, args.output / f"{shape}.tif", shape) for shape in args.shapes]
    (args.output / "oracle.json").write_text(json.dumps(rows, indent=2) + "\n")
    for row in rows:
        print(row["shape"], row["pixel_mismatches_vs_source"], row["mask_mismatches_vs_source"])
    if any(r["pixel_mismatches_vs_source"] or r["mask_mismatches_vs_source"] for r in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
