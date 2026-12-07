#!/usr/bin/env python3
"""Verify WCS coverage descriptions and exported grids against one source raster."""
import argparse
import hashlib
import json
import tempfile
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from xml.etree import ElementTree

import rasterio
from experiment import SHAPES, discover, request
from verify import compare


def describe(base, coverage, version, source):
    query = {"SERVICE": "WCS", "VERSION": version, "REQUEST": "DescribeCoverage"}
    if version == "1.0.0":
        query["COVERAGE"] = coverage
        root = "{http://www.opengis.net/wcs}CoverageDescription"
        id_path = ".//{*}CoverageOffering/{*}name"
        nil_path = ".//{*}nullValues/{*}singleValue"
    else:
        query["COVERAGEID"] = coverage
        root = "{http://www.opengis.net/wcs/2.0}CoverageDescriptions"
        id_path = ".//{*}CoverageId"
        nil_path = ".//{*}NilValues/{*}nilValue"
    url = f"{base.rstrip('/')}/ogc/services/default/wcs?{urlencode(query)}"
    with urlopen(url, timeout=60) as response:
        body = response.read()
    doc = ElementTree.fromstring(body)
    high = doc.findtext(".//{*}GridEnvelope/{*}high")
    nodata = [float(element.text) for element in doc.findall(nil_path)]
    if (doc.tag != root or doc.findtext(id_path) != coverage or
            high != f"{source.width - 1} {source.height - 1}" or nodata != [source.nodata]):
        raise ValueError(f"Invalid {version} coverage description: {doc.tag}, {high}, {nodata}")
    return {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), "coverage": coverage,
            "grid_high": high, "nodata": nodata}


def verify_arm(base, source, directory, verify_wcs2):
    coverage = discover(base)
    descriptions = {version: describe(base, coverage, version, source) for version in ("1.0.0", "2.0.1")}
    grids = {}
    for shape in SHAPES:
        path = directory / f"{shape}.tif"
        path.write_bytes(request(base, shape, coverage))
        result = compare(source, path, shape)
        if result["pixel_mismatches_vs_source"] or result["mask_mismatches_vs_source"]:
            raise ValueError(f"{base}: {shape} differs from source")
        grids[shape] = result
    result = {"descriptions": descriptions, "grids": grids}
    if verify_wcs2:
        west, south, east, north = SHAPES["aligned"]
        query = urlencode([("SERVICE", "WCS"), ("VERSION", "2.0.1"), ("REQUEST", "GetCoverage"),
                           ("COVERAGEID", coverage), ("FORMAT", "image/tiff"),
                           ("SUBSET", f"Long({west},{east})"), ("SUBSET", f"Lat({south},{north})"),
                           ("SCALESIZE", "x(256),y(256)"), ("INTERPOLATION", "nearest")])
        with urlopen(f"{base.rstrip('/')}/ogc/services/default/wcs?{query}", timeout=150) as response:
            if response.status != 200 or response.headers.get_content_type() != "image/tiff":
                raise ValueError(f"WCS 2 aligned coverage: {response.status}, {response.headers.get_content_type()}")
            path = directory / "wcs2-aligned.tif"
            path.write_bytes(response.read())
        result["wcs2_grid"] = {"query": query, "grid": compare(source, path, "aligned")}
        if any(result["wcs2_grid"]["grid"][key] for key in ("pixel_mismatches_vs_source", "mask_mismatches_vs_source")):
            raise ValueError("WCS 2 aligned product differs from source")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--wcs2-grid", action="store_true", help="also verify an aligned WCS 2 GetCoverage")
    args = parser.parse_args()
    with rasterio.open(args.source) as source, tempfile.TemporaryDirectory() as temp:
        if source.count != 1 or source.nodata is None:
            parser.error("this experiment requires a single-band source with NoData")
        arms = {name: verify_arm(getattr(args, name), source, Path(temp), args.wcs2_grid) for name in ("baseline", "candidate")}
    receipt = {"source_sha256": hashlib.sha256(args.source.read_bytes()).hexdigest(), **arms}
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    if arms["baseline"] != arms["candidate"]:
        raise SystemExit("WCS description or GetCoverage product changed between images")


if __name__ == "__main__":
    main()
