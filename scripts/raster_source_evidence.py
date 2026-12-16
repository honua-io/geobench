"""Verify native endpoint controls and fixed coverage windows against the staged GeoTIFF."""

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
        pairs = [(k, v) for k, v in pairs if k not in {"SUBSET", "SCALESIZE", "SCALEFACTOR", "FORMAT"}]
        pairs.extend(window_params("2.0.1", bbox, size, size))
        pairs.append(("FORMAT", "image/tiff"))
        return url._replace(query=urllib.parse.urlencode(pairs)).geturl()
    if spec["protocol"] == "wcs":
        params.update(BBOX=bbox, WIDTH=size, HEIGHT=size, FORMAT="image/tiff" if server == "honua" else "GeoTIFF")
    else:
        params.update(bbox=bbox, size=f"{size},{size}", format="tiff")
    return url._replace(query=urllib.parse.urlencode(params)).geturl()


# The generated source has 0.05-degree square pixels. Sizes are native cells per side.
SOURCE_CELLS = {"small": 2, "medium": 100, "large": 600, "hd512": 100, "native256": 256,
                "source16": 16, "source384": 384}


def aligned_bbox(name):
    span = SOURCE_CELLS[name] * 0.05
    return f"-61.1,{31.1 - span:.1f},{-61.1 + span:.1f},31.1"


def output_size(name):
    return 512 if name == "hd512" else 256


NATIVE256_BBOX = aligned_bbox("native256")


def nearest_pixels(values, mask, size):
    if size and values.shape != (size, size):
        import numpy as np

        # floor((k + 1/2) * source_size / output_size) at each output pixel center.
        centers = 2 * np.arange(size) + 1
        indices = np.ix_(centers * values.shape[0] // (2 * size), centers * values.shape[1] // (2 * size))
        return values[indices], mask[indices]
    return values, mask


def source_band(src, window, size=None):
    # Read native pixels first so GDAL cannot silently choose a decimated overview.
    values, mask = nearest_pixels(src.read(1, window=window), src.read_masks(1, window=window), size)
    expected = {
        "dtype": values.dtype.name,
        "sample_sha256": hashlib.sha256(values.astype(values.dtype.newbyteorder("<"), copy=False).tobytes()).hexdigest(),
        "mask_sha256": hashlib.sha256(mask.tobytes()).hexdigest(),
    }
    return expected, int((mask != 0).sum())


def aligned_source(src, name):
    from affine import Affine
    from rasterio.windows import Window

    bbox = aligned_bbox(name)
    size = output_size(name)
    window = src.window(*map(float, bbox.split(",")))
    values = (window.col_off, window.row_off, window.width, window.height)
    col, row, width, height = map(round, values)
    if (any(abs(value - round(value)) > 1e-7 for value in values)
            or (width, height) != (SOURCE_CELLS[name], SOURCE_CELLS[name])
            or min(col, row) < 0 or col + width > src.width or row + height > src.height):
        return {"status": "unaligned", "bbox": bbox}
    window = Window(col, row, width, height)
    expected, valid = source_band(src, window, size)
    transform = src.window_transform(window) * Affine.scale(width / size, height / size)
    return {"status": "aligned", "bbox": bbox, "column": col, "row": row,
            "source_width": width, "source_height": height, "output_size": size,
            "transform": list(transform.to_gdal()), "band": expected, "valid_pixels": valid}


def matches_aligned_request(entry, name):
    if name not in SOURCE_CELLS or not entry.get("url"):
        return False
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(entry["url"]).query)
    size = str(output_size(name))
    bounds = tuple(map(float, aligned_bbox(name).split(",")))
    west, south, east, north = bounds
    try:
        if entry.get("protocol") == "wcs" and query.get("VERSION") == ["2.0.1"]:
            axes = {}
            for subset in query.get("SUBSET", []):
                match = re.fullmatch(r"(Long|Lat)\(([^(),]+),([^(),]+)\)", subset)
                if not match or match[1] in axes:
                    return False
                axes[match[1]] = float(match[2]), float(match[3])
            scale = {k: v for k, v in query.items() if k in {"SCALEFACTOR", "SCALESIZE", "SCALEAXES", "SCALEEXTENT"}}
            return (axes == {"Long": (west, east), "Lat": (south, north)}
                    and (scale == {"SCALESIZE": [f"i({size}),j({size})"]}
                         or (name == "small" and scale == {"SCALEFACTOR": ["128"]})))
        if entry.get("protocol") == "wcs":
            return (len(query.get("BBOX", [])) == 1 and tuple(map(float, query["BBOX"][0].split(","))) == bounds
                    and query.get("WIDTH") == [size] and query.get("HEIGHT") == [size]
                    and query.get("CRS") == ["EPSG:4326"])
        if entry.get("protocol") == "imageserver":
            return (len(query.get("bbox", [])) == 1 and tuple(map(float, query["bbox"][0].split(","))) == bounds
                    and query.get("size") == [f"{size},{size}"]
                    and query.get("bboxSR") == ["4326"] and query.get("imageSR") == ["4326"])
    except ValueError:
        return False
    return False


def aligned_difference(path, source, entry, body):
    """Explain a failed fixed-window check using the original reply, without changing the verdict."""
    pixels = entry.get("decoded_pixels") or {}
    size = source.get("output_size")
    if (source.get("status") != "aligned" or not matches_aligned_request(entry, entry["request"])
            or entry.get("image_format") != "tiff" or pixels.get("status") != "decoded"
            or entry.get("dimensions") != {"width": size, "height": size}
            or len(pixels["bands"]) != 1 or pixels.get("crs") != "EPSG:4326"):
        return None
    delta = [actual - expected for actual, expected in zip(pixels["transform"], source["transform"], strict=True)]
    if (all(pixels["bands"][0].get(key) == value for key, value in source["band"].items())
            and all(abs(offset) <= 5e-9 for offset in delta)):
        return None

    import numpy as np
    import rasterio
    from rasterio.io import MemoryFile
    from rasterio.windows import Window

    try:
        window = Window(source["column"], source["row"], source["source_width"], source["source_height"])
        with rasterio.open(path, driver="GTiff") as src, MemoryFile(body) as memory, memory.open(driver="GTiff") as dst:
            raw, valid = src.read(1, window=window), src.read_masks(1, window=window)
            expected, mask = nearest_pixels(raw, valid, size)
            samples, observed_mask = dst.read(1), dst.read_masks(1)
            result = {
                "pixels": size * size,
                "different_samples": int(np.count_nonzero(samples != expected)),
                "different_masks": int(np.count_nonzero(observed_mask != mask)),
                "transform_delta": delta,
            }
            # Diagnostic only. A two-stage reduction is never an accepted reference.
            if source["source_width"] >= 2 * size:
                reduced, reduced_mask = nearest_pixels(raw[::2, ::2], valid[::2, ::2], size)
                result["matches_stride_2_samples_and_mask"] = (
                    np.array_equal(samples, reduced) and np.array_equal(observed_mask, reduced_mask)
                )
            return result
    except (ValueError, OSError, rasterio.errors.RasterioError) as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}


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
            fixed = sorted({spec["request"] for spec in specs if spec.get("window_mode") == "aligned"
                            and spec.get("request") in SOURCE_CELLS})
            if fixed:
                receipt["aligned_windows"] = {name: aligned_source(src, name) for name in fixed}
            if any(spec.get("request") == "native256" for spec in specs):
                receipt["native256"] = (receipt.get("aligned_windows", {}).get("native256")
                                        or aligned_source(src, "native256"))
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
            if entry.get("window_mode") == "aligned":
                name = entry.get("request")
                if matches_aligned_request(entry, name):
                    entry["aligned_source"] = (source.get("aligned_windows") or {}).get(name) or {}
                else:
                    entry["aligned_source"] = {"status": "request_mismatch"}
            if entry.get("request") == "native256":
                entry["native256_source"] = ((source.get("native256") or {}) if matches_aligned_request(entry, "native256")
                                             else {"status": "request_mismatch"})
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
    modes = {entry.get("window_mode") or "moving" for entry in entries}
    if len(modes) > 1 or modes - {"moving", "aligned"}:
        return "Not comparable", "Coverage workload window modes differ or are unknown"
    aligned = modes == {"aligned"}
    if aligned or entries[0].get("request") == "native256":
        for entry in entries:
            name = entry.get("request")
            source = entry.get("aligned_source" if aligned else "native256_source") or {}
            if source.get("status") in ("unaligned", "request_mismatch"):
                return "Not comparable", f"Fixed {name} bounds or output size differ from the prescribed source window"
            if source.get("status") != "aligned" or not source.get("valid_pixels"):
                return "Partial", f"The fixed {name} source crop is unverified or contains no valid pixels"
            if aligned:
                if (name not in SOURCE_CELLS or source.get("bbox") != aligned_bbox(name)
                        or source.get("source_width") != SOURCE_CELLS[name] or source.get("source_height") != SOURCE_CELLS[name]
                        or source.get("output_size") != output_size(name)
                        or entry.get("dimensions") != {"width": output_size(name), "height": output_size(name)}):
                    return "Not comparable", "Source reference dimensions or fixed scenario bounds differ"
                if entry.get("image_format") != "tiff":
                    return "Partial", "Fixed-window source values and georeferencing require a numeric GeoTIFF"
            if entry.get("image_format") == "tiff":
                decoded = entry["decoded_pixels"]
                band = source.get("band") or {}
                grid = source.get("transform") or []
                if len(grid) != 6 or not all(band.get(key) for key in ("dtype", "sample_sha256", "mask_sha256")):
                    return "Partial", f"The fixed {name} source receipt lacks band or grid evidence"
                if (len(decoded["bands"]) != 1 or any(decoded["bands"][0].get(k) != v for k, v in band.items())
                        or decoded["crs"] != "EPSG:4326" or any(
                            not math.isclose(a, b, rel_tol=0, abs_tol=5e-9)
                            for a, b in zip(grid, decoded["transform"], strict=True))):
                    return "Not comparable", f"Decoded {name} GeoTIFF samples, mask or grid differ from the source crop"
    return "Comparable", "Staged source, native endpoint windows and decoded scenario products verified"
