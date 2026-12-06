#!/usr/bin/env python3
"""Verify the two WCS descriptions and six coverage grids against one source raster."""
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


def verify_arm(base, source, directory):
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
    return {"descriptions": descriptions, "grids": grids}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    with rasterio.open(args.source) as source, tempfile.TemporaryDirectory() as temp:
        if source.count != 1 or source.nodata is None:
            parser.error("this experiment requires a single-band source with NoData")
        arms = {name: verify_arm(getattr(args, name), source, Path(temp)) for name in ("baseline", "candidate")}
    receipt = {"source_sha256": hashlib.sha256(args.source.read_bytes()).hexdigest(), **arms}
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    if arms["baseline"] != arms["candidate"]:
        raise SystemExit("WCS description or GetCoverage product changed between images")


if __name__ == "__main__":
    main()
