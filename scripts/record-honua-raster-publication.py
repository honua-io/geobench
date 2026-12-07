"""Record the storage IDs and public WCS coverage published by Honua's raster import."""

import argparse
import json
import os
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import urlopen
from xml.etree import ElementTree

WCS = "{http://www.opengis.net/wcs}"


def discover_coverage(fetch, requested=None):
    capabilities = ElementTree.fromstring(fetch("GetCapabilities", {}))
    names = [node.text for node in capabilities.findall(f".//{WCS}CoverageOfferingBrief/{WCS}name")]
    if requested and requested in names:
        coverage = requested
    elif not requested and len(names) == 1 and names[0]:
        coverage = names[0]
    else:
        raise ValueError(f"Expected one matching WCS coverage, requested={requested!r}, advertised={names!r}")
    description = ElementTree.fromstring(fetch("DescribeCoverage", {"coverage": coverage}))
    described = [node.text for node in description.findall(f".//{WCS}CoverageOffering/{WCS}name")]
    if described != [coverage]:
        raise ValueError(f"DescribeCoverage for {coverage!r} returned {described!r}")
    return coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("service")
    parser.add_argument("layer_id", type=int)
    parser.add_argument("raster_id", type=int)
    parser.add_argument("sha256")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--wcs", action="store_true")
    args = parser.parse_args()
    receipt = {"source_sha256": args.sha256, "service": args.service,
               "storage_layer_id": args.layer_id, "raster_id": args.raster_id, "display_tiles": 0}
    if args.wcs:
        path = os.getenv("HONUA_WCS_PATH") or f"/ogc/services/{quote(args.service, safe='')}/wcs"
        receipt["wcs_path"] = path

        def fetch(operation, params):
            query = urlencode({"service": "WCS", "version": "1.0.0", "request": operation, **params})
            with urlopen(f"{args.base_url.rstrip('/')}{path}?{query}", timeout=30) as res:
                xml = res.read()
            if args.output_dir:
                (args.output_dir / f"honua-wcs-{operation}.xml").write_bytes(xml)
            return xml

        requested = os.getenv("HONUA_WCS_COVERAGE") or os.getenv("WCS_COVERAGE")
        receipt["wcs_coverage"] = discover_coverage(fetch, requested)
    data = json.dumps(receipt, indent=2)
    if args.output_dir:
        (args.output_dir / "honua-raster-publication.json").write_text(data + "\n")
    print(data)


if __name__ == "__main__":
    main()
