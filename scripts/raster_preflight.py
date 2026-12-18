"""Retain and independently replay private aligned GeoTIFF preflight evidence.

Only the existing untimed requests are retained. No response headers, error
pages, or server-supplied filenames are written to the private body directory.
"""

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

from evidence_json import unique_json
from raster_evidence import decoded_raster_pixels, raster_shape
from raster_source_evidence import (
    aligned_bbox,
    aligned_difference,
    output_size,
    verify_source_window,
)
from wcs_request import coverage_url

MAX_TIFF_BYTES = 2 * 1024 * 1024
SERVERS = ("honua", "geoserver")
PRODUCTS = {
    "wcs": ("small", "medium", "large", "native256", "source16", "source384"),
    "cog-export": ("small", "medium", "large", "hd512", "native256"),
}
SCENARIOS = {f"{track}/{name}" for track, names in PRODUCTS.items() for name in names}


def _require(condition, message):
    if not condition:
        raise ValueError(f"raster preflight: {message}")


def _identical(actual, expected, label):
    # In particular, a JSON true cannot stand in for one differing pixel.
    _require(json.dumps(actual, sort_keys=True, allow_nan=False) ==
             json.dumps(expected, sort_keys=True, allow_nan=False), f"{label} differs from replay")


def _receipt(body):
    return {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}


def _filename(scenario):
    _require(scenario in SCENARIOS, "unknown scenario")
    return scenario.replace("/", "-") + ".tif"


def _native(protocol):
    _require(protocol in ("wcs", "imageserver"), "unknown native protocol")
    return f"native-{protocol}.tif"


def _directory(path):
    _require(not path.is_symlink() and path.is_dir(), f"missing or unsafe {path.name} directory")


@contextmanager
def _private_arm(directory, server):
    # The k6 results directory is writable by other users. Anchor writes to
    # the opened private directory, even if someone replaces its pathname.
    root = directory / "raster-preflight"
    root.mkdir(mode=0o700, exist_ok=True)
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        info = os.fstat(root_fd)
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "unsafe retention directory")
        os.mkdir(server, mode=0o700, dir_fd=root_fd)
        arm_fd = os.open(server, flags, dir_fd=root_fd)
        try:
            yield arm_fd
        finally:
            os.close(arm_fd)
    finally:
        os.close(root_fd)


def _save(arm, name, body):
    _require(0 < len(body) <= MAX_TIFF_BYTES and raster_shape(body)["image_format"] == "tiff",
             "invalid or oversized TIFF")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=arm), "wb") as out:
        out.write(body)


def retain(directory, audit, samples, controls):
    """Capture healthy and mismatched products alike. Incomplete audits remain diagnostic only."""
    server = audit["server"]
    _require(server in SERVERS, "unknown server")
    with _private_arm(directory, server) as arm:
        for entry, body in samples:
            if (entry["status"] == 200 and entry.get("raster_header_valid") is True
                    and entry.get("decoded_pixels", {}).get("status") == "decoded"):
                _save(arm, _filename(f"{entry['suite']}/{entry['request']}"), body)
        for control in audit["raster_source"]["endpoints"]:
            if control["status"] in ("verified", "mismatch"):
                body = controls[control["url"]]
                _save(arm, _native(control["protocol"]), body)
                control.update(_receipt(body))


def _read(path, limit=1024 * 1024):
    _require(not path.is_symlink() and path.is_file(), f"missing or unsafe {path.name}")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, f"invalid {path.name} size")
        body = stream.read(info.st_size + 1)
        _require(len(body) == info.st_size, f"changed {path.name} size")
        return body


def _json(path):
    return unique_json(_read(path), path.name)


def _request(server, scenario, coverage):
    """Derive the publication profile route without consulting recorded URLs or the live environment."""
    suite, name = scenario.split("/")
    size = output_size(name)
    bbox = aligned_bbox(name)
    if server == "honua" and suite == "cog-export":
        protocol = "imageserver"
        url = "http://localhost:8081/rest/services/default/ImageServer/exportImage?" + urlencode({
            "bbox": bbox, "bboxSR": "4326", "imageSR": "4326", "size": f"{size},{size}",
            "format": "tiff", "f": "image", "interpolation": "RSP_NearestNeighbor",
        })
    else:
        protocol = "wcs"
        if server == "geoserver":
            base, coverage = "http://localhost:8082/geoserver/wcs", "geobench:bench_raster"
        else:
            base = "http://localhost:8081/ogc/services/default/wcs"
        scale = 128 if server == "geoserver" and name == "small" else None
        url = coverage_url(base, server, coverage, bbox, size, size, "image/tiff", scale_factor=scale)
    return {"family": "raster", "protocol": protocol, "suite": suite, "request": name, "url": url,
            "window_mode": "aligned", "expected_format": "tiff", "expected_dimensions": {"width": size, "height": size}}


def _source(path, server, specs, arm, audit):
    # GeoServer serves both tracks through one WCS endpoint. Honua has two
    # independent native controls. Generate the URLs from the source grid.
    controls = {}

    def fetch(url):
        protocol = "imageserver" if "/ImageServer/exportImage?" in url else "wcs"
        body = _read(arm / _native(protocol), MAX_TIFF_BYTES)
        controls[url] = _receipt(body)
        return 200, "image/tiff", body

    source = verify_source_window(path, specs, server, fetch)
    _require(source["status"] == "verified", f"{server} native control mismatch")
    for endpoint in source["endpoints"]:
        endpoint.update(controls[endpoint["url"]])
    _identical(audit["raster_source"], source, f"{server} source and native controls")
    return source


def _product(path, server, spec, arm, entry, window):
    scenario = f"{spec['suite']}/{spec['request']}"
    label = f"{server} {scenario}"
    _require(window["status"] == "aligned" and window["valid_pixels"] > 0, f"{label} invalid source window")
    body = _read(arm / _filename(scenario), MAX_TIFF_BYTES)
    shape = raster_shape(body)
    _require(shape["image_format"] == "tiff" and shape["dimensions"] == spec["expected_dimensions"],
             f"{label} invalid TIFF header")
    pixels = decoded_raster_pixels(body, shape["dimensions"], "tiff")
    _require(pixels["status"] == "decoded" and len(pixels["bands"]) == 1 and pixels.get("crs") == "EPSG:4326"
             and pixels["bands"][0]["dtype"] == window["band"]["dtype"], f"{label} invalid decoded TIFF")
    # GDAL on the replay host can differ from the capture host. Require the
    # captured version but compare every actual decoded field independently.
    version = entry["decoded_pixels"]["gdal_version"]
    _require(isinstance(version, str) and version.strip(), f"{label} missing GDAL version")
    content_type = entry["content_type"]
    _require(isinstance(content_type, str), f"{label} malformed content type")
    expected = {**spec, **shape, **_receipt(body), "status": 200, "content_type": content_type,
                "raster_header_valid": True, "decoded_pixels": {**pixels, "gdal_version": version},
                "summary": shape["summary"] + "; header_valid=True; pixels=decoded"}
    difference = aligned_difference(path, window, expected, body)
    if difference is not None:
        _require(difference.get("different_samples", 0) > 0 or difference.get("different_masks", 0) > 0,
                 f"{label} grid-only failure or unavailable pixel comparison")
        expected["source_difference"] = difference
    _identical(entry, expected, label)
    return difference is not None


def verify(directory, scenarios, source_sha256):
    """Return failed products per server from one pair's results directory, offline."""
    try:
        import rasterio
    except (ImportError, OSError) as exc:
        raise ValueError("raster preflight replay requires Rasterio") from exc

    directory = Path(directory)
    _directory(directory)
    _require(scenarios and set(scenarios) <= SCENARIOS, "missing or unexpected scenarios")
    _require(re.fullmatch("[a-f0-9]{64}", source_sha256), "invalid source pin")
    path = directory / "bench_raster.tif"
    _require(hashlib.sha256(_read(path, 64 * 1024 * 1024)).hexdigest() == source_sha256,
             "staged source digest differs")
    _require(_read(directory / "raster-source.sha256") == f"{source_sha256}  bench_raster.tif\n".encode(),
             "source receipt differs")
    publication = _json(directory / "honua-raster-publication.json")
    coverage = publication["wcs_coverage"]
    _require(publication["source_sha256"] == source_sha256 and publication["service"] == "default"
             and publication["wcs_path"] == "/ogc/services/default/wcs" and re.fullmatch(r"coverage_[0-9]+", coverage)
             and type(publication["display_tiles"]) is int and publication["display_tiles"] == 0,
             "wrong Honua raster publication")
    root = directory / "raster-preflight"
    _directory(root)
    _require({p.name for p in root.iterdir()} == set(SERVERS), "expected both server directories")
    failures = {}
    # Ignore neighboring aux.xml, .msk and overview files in an imported archive.
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_PAM_ENABLED="NO"):
        for server in SERVERS:
            arm = root / server
            _directory(arm)
            audit = _json(directory / f"{server}-response-shapes.json")
            specs = [_request(server, f"{suite}/{name}", coverage)
                     for suite, names in PRODUCTS.items() for name in names if f"{suite}/{name}" in scenarios]
            _require(audit["server"] == server and audit["tests"] == list(PRODUCTS)
                     and len(audit["entries"]) == len(specs), f"{server} wrong audit scope")
            files = {_filename(s) for s in scenarios} | {_native(spec["protocol"]) for spec in specs}
            _require({p.name for p in arm.iterdir()} == files, f"{server} missing or unexpected response bodies")
            source = _source(path, server, specs, arm, audit)
            _require(source["source_sha256"] == source_sha256, "source changed during replay")
            for spec, entry in zip(specs, audit["entries"], strict=True):
                window = source["aligned_windows"][spec["request"]]
                if _product(path, server, spec, arm, entry, window):
                    failures.setdefault(f"{spec['suite']}/{spec['request']}", []).append(server)
    return failures
