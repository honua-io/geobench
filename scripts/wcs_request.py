"""Build GeoBench GetCoverage requests for the native EPSG:4326 raster."""

import argparse
import urllib.parse


def window_params(version, bbox, width, height, *, scale_factor=None):
    if version == "2.0.1":
        west, south, east, north = bbox.split(",")
        return [("SUBSET", f"Long({west},{east})"), ("SUBSET", f"Lat({south},{north})"),
                ("SCALEFACTOR", str(scale_factor)) if scale_factor is not None else ("SCALESIZE", f"i({width}),j({height})")]
    return [("BBOX", bbox), ("WIDTH", width), ("HEIGHT", height)]


def coverage_url(base, server, coverage, bbox, width, height, image_format, *, scale_factor=None):
    version = "2.0.1" if server == "geoserver" else "1.0.0"
    params = [("SERVICE", "WCS"), ("VERSION", version), ("REQUEST", "GetCoverage")]
    if version == "2.0.1":
        params.append(("COVERAGEID", coverage.replace(":", "__", 1)))
        if image_format.lower() == "geotiff":
            image_format = "image/tiff"
    else:
        params.extend([("COVERAGE", coverage), ("CRS", "EPSG:4326")])
    params.extend(window_params(version, bbox, width, height, scale_factor=scale_factor))
    params.append(("FORMAT", image_format))
    return f"{base}?{urllib.parse.urlencode(params)}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("server", choices=("honua", "geoserver"))
    parser.add_argument("coverage")
    parser.add_argument("bbox")
    parser.add_argument("width", type=int)
    parser.add_argument("height", type=int)
    parser.add_argument("format")
    args = parser.parse_args()
    print(coverage_url(args.base, args.server, args.coverage, args.bbox, args.width, args.height, args.format))
