"""Compare one off-load GeoTIFF window per raster endpoint to the actual staged input."""

from __future__ import annotations

import hashlib
import math
import re
import urllib.parse
from pathlib import Path

from raster_evidence import compare_raster_samples, decoded_raster_pixels, raster_shape
from wcs_request import window_params


def aligned_request_url(spec, bbox, size, server):
    url = urllib.parse.urlsplit(spec["url"])
    pairs = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
    params = dict(pairs)
    if spec["protocol"] == "wcs" and params.get("VERSION") == "2.0.1":
        pairs = [(k, v) for k, v in pairs if k not in {"SUBSET", "SCALESIZE", "FORMAT"}]
        pairs.extend(window_params("2.0.1", bbox, size, size))
        pairs.append(("FORMAT", "image/tiff"))
        return url._replace(query=urllib.parse.urlencode(pairs)).geturl()
    if spec["protocol"] == "wcs":
        params.update(BBOX=bbox, WIDTH=size, HEIGHT=size, FORMAT="image/tiff" if server == "honua" else "GeoTIFF")
    else:
        params.update(bbox=bbox, size=f"{size},{size}", format="tiff")
    return url._replace(query=urllib.parse.urlencode(params)).geturl()


NATIVE256_BBOX = "-61.1,18.3,-48.3,31.1"


def source_band(src, window):
    values = src.read(1, window=window)
    mask = src.read_masks(1, window=window)
    expected = {
        "dtype": values.dtype.name,
        "sample_sha256": hashlib.sha256(values.astype(values.dtype.newbyteorder("<"), copy=False).tobytes()).hexdigest(),
        "mask_sha256": hashlib.sha256(mask.tobytes()).hexdigest(),
    }
    return expected, int((mask != 0).sum())


def native256_source(src):
    from rasterio.windows import Window

    window = src.window(*map(float, NATIVE256_BBOX.split(",")))
    values = (window.col_off, window.row_off, window.width, window.height)
    col, row, width, height = map(round, values)
    if (any(abs(value - round(value)) > 1e-7 for value in values) or (width, height) != (256, 256)
            or min(col, row) < 0 or col + width > src.width or row + height > src.height):
        return {"status": "unaligned", "bbox": NATIVE256_BBOX}
    window = Window(col, row, width, height)
    expected, valid = source_band(src, window)
    return {"status": "aligned", "bbox": NATIVE256_BBOX, "column": col, "row": row,
            "transform": list(src.window_transform(window).to_gdal()),
            "band": expected, "valid_pixels": valid}


def verify_source_window(path: Path, specs, server, fetch):
    """Use a native-resolution crop to eliminate resampler differences from this check."""
    receipt = {"filename": path.name, "endpoints": []}
    try:
        with path.open("rb") as stream:
            receipt["source_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        import rasterio
        from rasterio.io import MemoryFile
        from rasterio.windows import Window
    except (ImportError, OSError) as exc:
        return {**receipt, "status": "unavailable", "reason": type(exc).__name__}

    try:
        with rasterio.open(path, driver="GTiff") as src:
            if (src.crs is None or src.crs.to_epsg() != 4326 or src.count != 1 or
                    not src.transform.is_rectilinear or src.transform.a <= 0 or src.transform.e >= 0):
                return {**receipt, "status": "unverified", "reason": "expected north-up single-band EPSG:4326 input"}
            size = min(64, src.width, src.height)
            col, row = (src.width - size) // 3, (src.height - size) // 3
            window = Window(col, row, size, size)
            transform = src.window_transform(window)
            box = ",".join(format(x, ".15g") for x in src.window_bounds(window))
            expected, valid = source_band(src, window)
            receipt.update(window={"column": col, "row": row, "size": size, "bbox": box, "crs": "EPSG:4326"},
                           expected=expected, valid_pixels=valid)
            if any(spec.get("request") == "native256" for spec in specs):
                receipt["native256"] = native256_source(src)
    except (rasterio.errors.RasterioError, ValueError, OSError) as exc:
        return {**receipt, "status": "error", "reason": type(exc).__name__}

    seen = set()
    for spec in specs:
        url = aligned_request_url(spec, box, size, server)
        if url in seen:
            continue
        seen.add(url)
        result = {"protocol": spec["protocol"], "url": url, "status": "error"}
        receipt["endpoints"].append(result)
        try:
            status, _, body = fetch(url)
            result["http_status"] = status
            shape = raster_shape(body)
            if status != 200 or shape["image_format"] != "tiff" or shape["dimensions"] != {"width": size, "height": size}:
                result["reason"] = "expected a successful native-window GeoTIFF"
                continue
            decoded = decoded_raster_pixels(body, shape["dimensions"], "tiff")
            if decoded["status"] != "decoded" or len(decoded["bands"]) != 1:
                result["reason"] = "expected one decoded band"
                continue
            observed = {key: decoded["bands"][0][key] for key in expected}
            with MemoryFile(body) as memory, memory.open(driver="GTiff") as dst:
                registered = dst.crs is not None and dst.crs.to_epsg() == 4326 and dst.transform.almost_equals(transform, 1e-8)
                result.update(observed=observed, grid_matches=registered)
            result["status"] = "verified" if observed == expected and registered else "mismatch"
        except (ValueError, OSError, rasterio.errors.RasterioError) as exc:
            result["reason"] = type(exc).__name__

    statuses = {result["status"] for result in receipt["endpoints"]}
    receipt["status"] = "verified" if statuses == {"verified"} and receipt["valid_pixels"] else "unverified"
    return receipt


def audited_shape_entries(audit, server):
    """Attach only the native-window attestation for the scoped coverage request."""
    source = audit.get("raster_source") or {}
    window = source.get("window") or {}
    endpoints = {(probe.get("protocol"), probe.get("url")): probe.get("status")
                 for probe in source.get("endpoints", [])}
    valid_pixels = source.get("valid_pixels", 0)
    entries = []
    for entry in audit.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("suite") in ("wcs", "cog-export"):
            status = None
            if (entry.get("protocol") in ("wcs", "imageserver") and entry.get("url")
                    and window.get("bbox") and window.get("size")):
                native_url = aligned_request_url(entry, window["bbox"], window["size"], server)
                status = endpoints.get((entry["protocol"], native_url))
            if status == "verified" and not (isinstance(valid_pixels, int) and valid_pixels > 0):
                status = "empty"
            entry = {**entry, "source_sha256": source.get("source_sha256"), "source_window_status": status}
            if entry.get("request") == "native256":
                entry["native256_source"] = source.get("native256") or {}
        entries.append(entry)
    return entries


def compare_raster_evidence(entries):
    verdict, note = compare_raster_samples(entries)
    if entries[0].get("suite") not in ("wcs", "cog-export") or verdict == "Not comparable":
        return verdict, note
    hashes = {entry.get("source_sha256") for entry in entries}
    known_hashes = {digest for digest in hashes if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)}
    if len(known_hashes) > 1:
        return "Not comparable", "Staged source GeoTIFF SHA-256 digests differ"
    statuses = {entry.get("source_window_status") for entry in entries}
    if "mismatch" in statuses:
        return "Not comparable", "A native endpoint window differs from the staged source GeoTIFF"
    if verdict != "Comparable":
        return verdict, note
    if hashes != known_hashes:
        return "Partial", "Saved samples lack a SHA-256 digest for each staged source GeoTIFF"
    if statuses != {"verified"}:
        return "Partial", "The native source window is unverified for one or more sampled endpoints"
    if entries[0].get("request") == "native256":
        for entry in entries:
            source = entry.get("native256_source") or {}
            if source.get("status") == "unaligned":
                return "Not comparable", "Fixed native256 bounds do not select a native 256 × 256 source window"
            if source.get("status") != "aligned" or not source.get("valid_pixels"):
                return "Partial", "The fixed native256 source crop is unverified or contains no valid pixels"
            if entry.get("image_format") == "tiff":
                decoded = entry["decoded_pixels"]
                band = source.get("band") or {}
                grid = source.get("transform") or []
                if len(grid) != 6 or not all(band.get(key) for key in ("dtype", "sample_sha256", "mask_sha256")):
                    return "Partial", "The fixed native256 source receipt lacks band or grid evidence"
                if (len(decoded["bands"]) != 1 or any(decoded["bands"][0].get(k) != v for k, v in band.items())
                        or decoded["crs"] != "EPSG:4326" or any(
                            not math.isclose(a, b, rel_tol=0, abs_tol=5e-9)
                            for a, b in zip(grid, decoded["transform"], strict=True))):
                    return "Not comparable", "Decoded native256 GeoTIFF samples, mask or grid differ from the source crop"
    return "Comparable", "Staged source, native endpoint windows and decoded scenario products verified"
