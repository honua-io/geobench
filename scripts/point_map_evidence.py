"""Replay point-map outlines against the seed-42 COPY fixture, independent of either renderer."""
import base64
import hashlib
import io
import json
import math
import re
import runpy
import tempfile
from contextlib import redirect_stderr
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRACKS = {"wms-getmap": "map", "wms-reprojection": "map", "wms-filtered": "filter",
          "geoservices-export": "export"}
# Keep in sync with HOTSPOTS and randomBbox in src/tests/helpers.js.
HOTSPOTS = ((-73.98, 40.75), (2.35, 48.86), (139.69, 35.69), (-46.63, -23.55), (151.21, -33.87))
SAMPLE = re.compile(r"POINT_MAP (\S+) ([a-f0-9]{64}) ([A-Za-z0-9+/=]+)")


def require(condition, message):
    if not condition:
        raise ValueError(message)


@lru_cache(maxsize=1)
def fixture():
    import numpy as np

    with tempfile.TemporaryDirectory() as tmp:
        sql = Path(tmp) / "init.sql"
        with redirect_stderr(io.StringIO()):
            runpy.run_path(str(ROOT / "data/small/generate.py"))["generate"](sql, 100_000)
        rows = []
        with sql.open() as stream:
            for line in stream:
                fields = line.rstrip("\n").split("\t")
                if len(fields) == 11 and fields[0].startswith("feature_"):
                    lon, lat = fields[10].split("(")[1].rstrip(")").split()
                    rows.append((float(lon), float(lat), int(fields[0][8:]), fields[1] == "park", float(fields[4])))
    require(len(rows) == 100_000, "unexpected point fixture")
    rows.sort()
    lon, lat, ids, parks, temp = np.array(rows).T.copy()
    return {"CRS:84": (lon, lat), "EPSG:3857": (6378137 * np.radians(lon),
            6378137 * np.arcsinh(np.tan(np.radians(lat))))}, ids.astype(int), parks.astype(bool), temp


def centers(bounds, crs, predicate):
    import numpy as np

    xmin, ymin, xmax, ymax = bounds
    require(crs in {"CRS:84", "EPSG:3857"} and all(map(math.isfinite, bounds))
            and xmax > xmin and ymax > ymin, "invalid map extent")
    coordinates, ids, parks, temp = fixture()
    x, y = coordinates[crs]
    # Include a margin for symbols centered just outside the viewport.
    dx, dy = (xmax - xmin) / 256, (ymax - ymin) / 256
    area = slice(*x.searchsorted([xmin - 6 * dx, xmax + 6 * dx]))
    pixels = (ymax - y[area]) / dy
    selected = (pixels >= -6) & (pixels < 262)
    if predicate == "category = 'park'":
        selected &= parks[area]
    elif predicate.startswith("temperature "):
        between = re.fullmatch(r"temperature BETWEEN ([-.\deE+]+) AND ([-.\deE+]+)", predicate)
        require(between, "unexpected range filter")
        low, high = map(float, between.groups())
        require(-20 <= low <= 40 and math.isclose(high - low, 10), "unexpected temperature range")
        selected &= (temp[area] >= low) & (temp[area] <= high)
    elif predicate:
        like = re.fullmatch(r"feature_name LIKE 'feature_(\d{1,3})%'", predicate)
        require(like, "unexpected prefix filter")
        selected &= np.char.startswith(ids[area].astype(str), like[1])
    return np.floor((x[area][selected] - xmin) / dx).astype(int), np.floor(pixels[selected]).astype(int)


def expand(mask, radius):
    import numpy as np

    for axis in (0, 1):
        enlarged = mask.copy()
        for k in range(1, radius + 1):
            enlarged |= np.roll(mask, k, axis) | np.roll(mask, -k, axis)
        mask = enlarged
    return mask


def check_pixels(png, x, y):
    """Require coverage in both directions while allowing subpixel rasterization differences."""
    import numpy as np
    from PIL import Image

    # Pillow can decode a truncated response without checking the IEND CRC.
    require(png.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"), "incomplete or invalid point map PNG")
    with Image.open(io.BytesIO(png)) as image:
        require(image.format == "PNG" and image.size == (256, 256) and not image.is_animated,
                "expected a 256 by 256 PNG")
        image.verify()
    with Image.open(io.BytesIO(png)) as image:
        rgba = np.asarray(image.convert("RGBA"))
    opacity = rgba[:, :, 3]
    # The common point symbol is a six-pixel disc. Do not require byte-identical antialiasing.
    points = np.zeros((280, 280), dtype=bool)
    points[y + 12, x + 12] = True
    visible = points[12:-12, 12:-12]
    solid = np.pad(opacity >= 128, 12)
    missing = visible & ~expand(solid, 1)[12:-12, 12:-12]
    unexpected = (opacity >= 16) & ~expand(points, 4)[12:-12, 12:-12]
    require(not missing.any(), f"missing point symbols at {missing.sum()} pixels")
    require(not unexpected.any(), f"unexpected ink at {unexpected.sum()} pixels")
    return bool(visible.any())


def verify_png(row, bounds, crs, predicate, cache):
    data = base64.b64decode(row["png"], validate=True)
    digest = hashlib.sha256(data).hexdigest()
    require(digest == row["sha256"], "point map digest mismatch")
    key = (digest, tuple(bounds), crs, predicate)
    if key not in cache:
        cache[key] = check_pixels(data, *centers(bounds, crs, predicate))
    return cache[key]


def check_window(bounds, crs, size):
    require(all(map(math.isfinite, bounds)), "invalid point map bounds")
    west, south, east, north = bounds
    if crs == "EPSG:3857":
        require(all(abs(v) <= 20037508.343 for v in bounds), "invalid projected point map bounds")
        west, east = (math.degrees(v / 6378137) for v in (west, east))
        south, north = (math.degrees(math.atan(math.sinh(v / 6378137))) for v in (south, north))

    # randomBbox rounds degrees before projecting to millimetres. Inverting
    # that projection introduces less than 5e-9 degrees of error per coordinate.
    observed = (west, south, east, north)
    tolerance = 5e-9
    half = size / 2
    for lon, lat in HOTSPOTS:
        if not (lon - size - tolerance <= west <= lon + tolerance
                and lat - size - tolerance <= south <= lat + tolerance):
            continue
        # Both axes use the same jitter from deterministicUnit's 32-bit grid.
        # Reconstruct the middle of the rounded west bin and both boundaries.
        # At an exact tie, JS toFixed(4) can round the two axes differently.
        for offset in (0, -0.00005, 0.00005):
            unit = (round(west, 4) + offset - lon + size) / size
            seed = min(max(round(unit * 2**32), 0), 2**32 - 1)
            jitter = -half + seed / 2**32 * size
            x, y = lon - half + jitter, lat - half + jitter
            expected = (x, y, min(180.0, x + size), y + size)  # Sydney may clip east.
            rounded = (float(Decimal.from_float(v).quantize(Decimal("0.0001"), ROUND_HALF_UP))
                       for v in expected)
            if all(abs(a - b) <= tolerance for a, b in zip(observed, rounded)):
                return
    raise ValueError("wrong point map scale or hotspot jitter")


def sample_parameters(track, scenario, params):
    bounds = list(map(float, params["BBOX"].split(",")))
    require(len(bounds) == 4, "invalid point map bounds")
    crs = "EPSG:3857" if track == "wms-reprojection" else "CRS:84"
    expected = ({"BBOXSR": "4326", "IMAGESR": "4326", "SIZE": "256,256"} if track == "geoservices-export"
                else {"CRS": crs, "WIDTH": "256", "HEIGHT": "256"})
    predicate = ""
    if track == "wms-filtered":
        predicate = params["CQL_FILTER"]
        expected["CQL_FILTER"] = predicate
        require(predicate.startswith({"equality": "category ", "range": "temperature ",
                                      "like": "feature_name "}[scenario]), "wrong filter")
    require(params == {**expected, "BBOX": params["BBOX"]}, "unexpected point map parameters")
    size = 5 if track == "wms-filtered" else {"small": 0.1, "medium": 5, "large": 30}[scenario]
    check_window(bounds, crs, size)
    return bounds, crs, predicate


def standard(log, track, counts):
    suffix = TRACKS[track]
    expected = {}
    for name, count in counts.items():
        require(type(count) in (float, int) and int(count) == count and count > 0, "invalid map request count")
        count = int(count)
        expected[f"{name}_{suffix}"] = set(range(min(3, count))) | set(range(256, count, 256))
    cache = {}
    with log.open() as stream:
        for line in stream:
            if "POINT_MAP " not in line:
                continue
            match = SAMPLE.search(line)
            require(match, f"{log}: malformed map sample")
            header = json.loads(base64.b64decode(match[1], validate=True))
            scenario, iteration = header["scenario"], header["iteration"]
            require(type(iteration) is int and iteration in expected.get(scenario, ()),
                    f"{log}: unexpected or duplicate point map sample")
            expected[scenario].remove(iteration)
            params = sample_parameters(track, scenario.removesuffix("_" + suffix), header["params"])
            try:
                verify_png({"sha256": match[2], "png": match[3]}, *params, cache)
            except ValueError as exc:
                raise ValueError(f"{log}: {scenario} sample {iteration}: {exc}") from exc
    require(not any(expected.values()), f"{log}: missing timed point map samples")


def sustained(directory, manifest, attempts):
    corpus = json.loads((ROOT / "config/raster-corpus-v1.json").read_text())
    require(manifest["corpus"] == corpus, "unexpected sustained map corpus")
    requests = {q["id"]: q for q in corpus["requests"]}
    cache = {}
    for attempt in attempts:
        for scenario in manifest["scenarios"]:
            for phase in ("warmup", "measurement"):
                prefix = directory / attempt["id"] / f"{scenario}-{phase}"
                path = Path(f"{prefix}-preflight.json")
                rows = json.loads(path.read_text())
                with Path(f"{prefix}.log").open() as stream:
                    logged = []
                    for line in stream:
                        if "PREFLIGHT " in line:
                            message = json.loads(line)["msg"]
                            logged.append(json.loads(message.removeprefix("PREFLIGHT ")))
                require(logged == [rows], f"{path}: map preflight log mismatch")
                require([row["id"] for row in rows] == list(requests), f"{path}: missing point map preflight")
                for row in rows:
                    request = requests[row["id"]]
                    require(row["failure"] is None and row["operation"] == request["operation"]
                            and row["crs"] == request["crs"], f"{path}: invalid map preflight")
                    if row["operation"] == "GetMap":
                        require(verify_png(row, request["bbox"], request["crs"], "", cache),
                                f"{path}: unexpectedly empty map")

