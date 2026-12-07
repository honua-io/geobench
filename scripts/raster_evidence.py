"""Read raster headers and compare off-load coverage samples. Rasterio is optional."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import sys
import warnings
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TIFF_SIGNATURES = {
    b"II*\x00": ("<", False),
    b"MM\x00*": (">", False),
    b"II+\x00": ("<", True),
    b"MM\x00+": (">", True),
}


def parse_png_dimensions(body: bytes) -> dict[str, int] | None:
    if len(body) < 33 or not body.startswith(PNG_SIGNATURE + b"\x00\x00\x00\x0dIHDR"):
        return None
    if zlib.crc32(body[12:29]) != struct.unpack_from(">I", body, 29)[0]:
        return None
    width, height = struct.unpack_from(">II", body, 16)
    return {"width": width, "height": height} if width and height else None


def parse_tiff_dimensions(body: bytes, endian: str, bigtiff: bool) -> dict[str, int] | None:
    """Read the first image directory only. Both dimension tags are scalar integers."""
    header_size, count_size, entry_size, value_size = (16, 8, 20, 8) if bigtiff else (8, 2, 12, 4)
    if len(body) < header_size:
        return None
    if bigtiff and struct.unpack_from(endian + "HH", body, 4) != (8, 0):
        return None
    offset = struct.unpack_from(endian + ("Q" if bigtiff else "I"), body, header_size - value_size)[0]
    if offset < header_size or offset + count_size > len(body):
        return None
    count = struct.unpack_from(endian + ("Q" if bigtiff else "H"), body, offset)[0]
    start = offset + count_size
    if start + count * entry_size + value_size > len(body):
        return None

    dimensions = {}
    formats = {3: "H", 4: "I"}
    if bigtiff:
        formats[16] = "Q"
    for entry in range(start, start + count * entry_size, entry_size):
        tag, kind, length = struct.unpack_from(endian + ("HHQ" if bigtiff else "HHI"), body, entry)
        if tag in (256, 257) and kind in formats and length == 1:
            name = "width" if tag == 256 else "height"
            value = struct.unpack_from(endian + formats[kind], body, entry + entry_size - value_size)[0]
            if not value or name in dimensions:
                return None
            dimensions[name] = value
    return dimensions if len(dimensions) == 2 else None


def decoded_raster_pixels(body: bytes, dimensions: dict[str, int], image_format: str) -> dict[str, Any]:
    """Optional off-load GDAL decoding through Rasterio. Hash native samples in little-endian row order."""
    try:
        import rasterio
        from rasterio.errors import NotGeoreferencedWarning, RasterioError
        from rasterio.io import MemoryFile
    except (ImportError, OSError):
        return {"status": "unavailable", "decoder": "rasterio"}

    driver = {"png": "PNG", "tiff": "GTiff"}[image_format]
    try:
        with warnings.catch_warnings(), MemoryFile(body) as source:
            warnings.simplefilter("ignore", NotGeoreferencedWarning)
            with source.open(driver=driver) as dataset:
                if (dataset.width, dataset.height) != (dimensions["width"], dimensions["height"]):
                    return {"status": "error", "reason": "decoded dimensions differ from header"}
                if not 1 <= dataset.count <= 16:
                    return {"status": "unverified", "reason": "band count outside audit bounds"}
                bands = []
                for index in dataset.indexes:
                    samples = dataset.read(index)
                    samples = samples.astype(samples.dtype.newbyteorder("<"), copy=False)
                    mask = dataset.read_masks(index)
                    nodata = dataset.nodatavals[index - 1]
                    band = {
                        "dtype": samples.dtype.name,
                        "color": dataset.colorinterp[index - 1].name,
                        "nodata": str(nodata) if nodata is not None and not math.isfinite(nodata) else nodata,
                        "sample_sha256": hashlib.sha256(samples.tobytes()).hexdigest(),
                        "mask_sha256": hashlib.sha256(mask.tobytes()).hexdigest(),
                        "invalid_pixels": int((mask == 0).sum()),
                    }
                    if band["color"] == "palette":
                        palette = sorted(dataset.colormap(index).items())
                        encoded_palette = json.dumps(palette, separators=(",", ":")).encode()
                        band["palette_sha256"] = hashlib.sha256(encoded_palette).hexdigest()
                    bands.append(band)
                result = {
                    "status": "decoded", "decoder": "rasterio", "gdal_version": rasterio.__gdal_version__,
                    "bands": bands,
                }
                if image_format == "tiff":
                    # Use authority codes when possible to compare equivalent CRS serializations.
                    crs = dataset.crs
                    result["crs"] = crs.to_string() if crs else None
                    result["transform"] = list(dataset.transform.to_gdal())
                return result
    except (RasterioError, OSError, ValueError) as exc:
        return {"status": "error", "reason": type(exc).__name__}


def raster_shape(body: bytes) -> dict[str, Any]:
    signature = None
    image_format = None
    dimensions = None
    if body.startswith(PNG_SIGNATURE):
        signature = image_format = "png"
        dimensions = parse_png_dimensions(body)
    elif header := TIFF_SIGNATURES.get(body[:4]):
        endian, bigtiff = header
        signature = ("bigtiff" if bigtiff else "tiff") + ("-le" if endian == "<" else "-be")
        image_format = "tiff"
        dimensions = parse_tiff_dimensions(body, endian, bigtiff)
    summary = f"bytes={len(body)}"
    if signature:
        summary += f"; signature={signature}"
    if dimensions:
        summary += f"; dimensions={dimensions['width']}x{dimensions['height']}"
    return {"dimensions": dimensions, "signature": signature, "image_format": image_format, "summary": summary}


def compare_raster_samples(entries: list[dict[str, Any]]) -> tuple[str, str]:
    dimensions = entries[0].get("dimensions") or {}
    if not all(isinstance(dimensions.get(axis), int) and dimensions[axis] > 0 for axis in ("width", "height")):
        return "Not comparable", "One or more raster dimensions are missing"
    if any(entry.get("dimensions") != dimensions for entry in entries):
        return "Not comparable", "Raster dimensions differ"
    if entries[0].get("suite") not in ("wcs", "cog-export"):
        return "Comparable", "Raster dimensions match; byte/hash differences are informational"

    if any(entry.get("raster_header_valid") is False for entry in entries):
        return "Not comparable", "One or more response signatures or dimensions differ from the request"
    if any(entry.get("raster_header_valid") is not True for entry in entries):
        return "Partial", "Dimensions match; saved samples lack a verified raster signature"
    if any(entry.get("image_format") not in ("tiff", "png") for entry in entries):
        return "Partial", "Saved samples lack a verified raster format"
    if any(entry["image_format"] != entries[0]["image_format"] for entry in entries):
        return "Not comparable", "Raster formats differ"
    decoded = [entry.get("decoded_pixels", {}) for entry in entries]
    if any(pixels.get("status") == "error" for pixels in decoded):
        return "Not comparable", "One or more raster bodies could not be decoded"
    if any(pixels.get("status") != "decoded" or not pixels.get("bands") for pixels in decoded):
        return "Partial", "Signatures and dimensions match; decoded pixels are unverified"
    if any(pixels["bands"] != decoded[0]["bands"] for pixels in decoded):
        return "Not comparable", "Decoded samples, band metadata or validity masks differ"
    if entries[0]["image_format"] == "tiff":
        if any(not pixels.get("crs") or len(pixels.get("transform", [])) != 6 for pixels in decoded):
            return "Partial", "GeoTIFF georeferencing is unverified"
        grid = decoded[0]["transform"]
        # Allow encoder roundoff far below one pixel, including for offsets near zero.
        tolerance = 1e-7 * max(abs(grid[i]) for i in (1, 2, 4, 5))
        for pixels in decoded[1:]:
            if pixels["crs"] != decoded[0]["crs"] or any(
                not math.isclose(a, b, rel_tol=0, abs_tol=tolerance)
                for a, b in zip(grid, pixels["transform"])
            ):
                return "Not comparable", "GeoTIFF coordinate reference systems or pixel grids differ"
    area = dimensions["width"] * dimensions["height"]
    data_bands = [band for band in decoded[0]["bands"] if band.get("color") != "alpha"]
    if data_bands and all(band.get("invalid_pixels") == area for band in data_bands):
        return "Partial", "All pixels are invalid in the sampled window"
    return "Comparable", "Decoded samples, band metadata and validity masks match"


if __name__ == "__main__":
    body = Path(sys.argv[1]).read_bytes()
    width, height = map(int, sys.argv[2:])
    shape = raster_shape(body)
    if shape["image_format"] != "tiff" or shape["dimensions"] != {"width": width, "height": height}:
        detail = shape["summary"]
        if body.lstrip().startswith(b"<") and len(body) < 65536:
            try:
                detail = " ".join(" ".join(ET.fromstring(body).itertext()).split())[:500] or detail
            except ET.ParseError:
                pass
        sys.exit(f"Expected a {width}x{height} GeoTIFF. Received {detail}")
