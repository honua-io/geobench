"""Replay point-map outlines against the seed-42 COPY fixture, independent of either renderer."""
import base64
import hashlib
import io
import math
import re
import runpy
import tempfile
from contextlib import redirect_stderr
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from evidence_json import unique_json

ROOT = Path(__file__).resolve().parents[1]
TRACKS = {"wms-getmap": "map", "wms-reprojection": "map", "wms-filtered": "filter",
          "geoservices-export": "export"}
# Keep in sync with HOTSPOTS in src/tests/helpers.js and pointMapBbox in map-samples.js.
HOTSPOTS = ((-73.98, 40.75), (2.35, 48.86), (139.69, 35.69), (-46.63, -23.55), (151.21, -33.87))
SAMPLE = re.compile(r"POINT_MAP (\S+) ([a-f0-9]{64}) ([A-Za-z0-9+/=]+)")


def require(condition, message):
    if not condition:
        raise ValueError(message)


class MissingSamples(ValueError):
    """Report scheduled samples that a log does not have. Every sample that it does have passed its checks.

    measured and warmup count the absent samples of each scenario. samples holds the evidence of the complete scenarios.
    """

    def __init__(self, log, measured, *, warmup=None, samples=None):
        self.measured = {name: count for name, count in measured.items() if count}
        self.warmup = {name: count for name, count in (warmup or {}).items() if count}
        self.samples = samples or {}
        super().__init__(f"{log}: missing timed samples {self.measured} and warmup samples {self.warmup}")

    @property
    def scenarios(self):
        return sorted(self.measured.keys() | self.warmup.keys())


def fixture_rows():
    """Read the exact COPY rows, shared by the PNG and vector tile oracles."""
    with tempfile.TemporaryDirectory() as tmp:
        sql = Path(tmp) / "init.sql"
        with redirect_stderr(io.StringIO()):
            runpy.run_path(str(ROOT / "data/small/generate.py"))["generate"](sql, 100_000)
        with sql.open() as stream:
            for line in stream:
                fields = line.rstrip("\n").split("\t")
                if len(fields) == 11 and fields[0].startswith("feature_"):
                    yield fields


@lru_cache(maxsize=1)
def fixture():
    import numpy as np

    rows = []
    for fields in fixture_rows():
        lon, lat = fields[10].split("(")[1].rstrip(")").split()
        rows.append((float(lon), float(lat), int(fields[0][8:]), fields[1] == "park", float(fields[4])))
    require(len(rows) == 100_000, "unexpected point fixture")
    rows.sort()
    lon, lat, ids, parks, temp = np.array(rows).T.copy()
    return {"CRS:84": (lon, lat), "EPSG:3857": (6378137 * np.radians(lon),
            6378137 * np.arcsinh(np.tan(np.radians(lat))))}, ids.astype(int), parks.astype(bool), temp


def _centers(bounds, crs, predicate):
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


def centers(bounds, crs, predicate):
    """Include clipped symbols from the adjacent world without adding visible centers."""
    import numpy as np

    cols, rows = _centers(bounds, crs, predicate)
    xmin, ymin, xmax, ymax = bounds
    half_world = 180 if crs == "CRS:84" else math.pi * 6378137
    margin = 6 * (xmax - xmin) / 256
    # Even a view ending just short of the antimeridian can show part of a
    # symbol across it. Shift the search window, never the image pixels.
    for distance, shift in ((xmin + half_world, 2 * half_world), (xmax - half_world, -2 * half_world)):
        if abs(distance) <= margin:
            adjacent, ys = _centers((xmin + shift, ymin, xmax + shift, ymax), crs, predicate)
            outside = adjacent < 0 if shift > 0 else adjacent >= 256
            cols = np.concatenate((cols, adjacent[outside]))
            rows = np.concatenate((rows, ys[outside]))
    return cols, rows


def expand(mask, radius):
    import numpy as np

    for axis in (0, 1):
        enlarged = mask.copy()
        for k in range(1, radius + 1):
            enlarged |= np.roll(mask, k, axis) | np.roll(mask, -k, axis)
        mask = enlarged
    return mask


@dataclass(frozen=True)
class PixelEvidence:
    visible: bool
    solid_edge: int
    possible_edge: int


def edge_bits(mask):
    """Keep only the perimeter, one bit per pixel in a fixed order."""
    import numpy as np

    border = np.concatenate((mask[0], mask[-1], mask[1:-1, 0], mask[1:-1, -1]))
    return int.from_bytes(np.packbits(border), "little")


def check_pixels(png, x, y):
    return inspect_pixels(png, x, y).visible


def inspect_pixels(png, x, y):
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
    # Source style is #2d69a5. Compositing antialiased edges can round channels.
    interior = opacity >= 225
    require(np.all(np.abs(rgba[interior, :3].astype(int) - [45, 105, 165]) <= 8),
            "incorrect point symbol color")
    # Check each visible center once. Zero padding keeps the 5x5 window on
    # its own edge. Allow for half or quarter discs and antialiasing, but a
    # single pixel cannot stand in for a symbol even in a corner.
    yy, xx = np.nonzero(visible)
    padded = np.pad(interior, 2)
    covered = sum(padded[yy + j, xx + i].astype(np.uint8)
                  for i in range(5) for j in range(5))
    clip_x = (xx < 2) | (xx >= 254)
    clip_y = (yy < 2) | (yy >= 254)
    minimum = np.where(clip_x & clip_y, 2, np.where(clip_x | clip_y, 3, 7))
    require(np.all(covered >= minimum), "insufficient point symbol area")
    # Only ink beyond the reach of every in-bounds center can demonstrate
    # clipping of an outside symbol. The other renderer gets a pixel of
    # tolerance in any direction, without wrapping across opposite borders.
    outside = ~expand(np.pad(visible, 4), 4)[4:-4, 4:-4]
    nearby = expand(np.pad(opacity >= 16, 1), 1)[1:-1, 1:-1]
    return PixelEvidence(bool(visible.any()), edge_bits(interior & outside), edge_bits(nearby))


def verify_png(row, bounds, crs, predicate, cache):
    data = base64.b64decode(row["png"], validate=True)
    digest = hashlib.sha256(data).hexdigest()
    require(digest == row["sha256"], "point map digest mismatch")
    key = (digest, tuple(bounds), crs, predicate)
    if key not in cache:
        cache[key] = inspect_pixels(data, *centers(bounds, crs, predicate))
    return cache[key]


def map_unit(iteration, salt):
    """Mirror the measured phase of map-samples.js (warmup has a separate seed)."""
    mask = 0xFFFFFFFF
    x = ((iteration + 1) * 19349663 ^ 42 ^ salt) & mask
    x = (x ^ (x >> 16)) * 0x85EBCA6B & mask
    x = (x ^ (x >> 13)) * 0xC2B2AE35 & mask
    return (x ^ (x >> 16)) / 2**32


def map_bbox(iteration, salt, width, projected):
    lon, lat = HOTSPOTS[math.floor(map_unit(iteration, salt) * len(HOTSPOTS))]
    # Integer units of 0.0001 degree. JS Math.round breaks ties towards +infinity.
    shift = math.floor(map_unit(iteration, salt ^ 0x9E3779B9) * width + 0.5) - width
    west, south = round(lon * 10000) + shift, round(lat * 10000) + shift
    bounds = (west, south, min(1800000, west + width), south + width)
    if not projected:
        return ",".join(f"{v / 10000:.4f}" for v in bounds)

    # Match raster-helpers.js's operation order and toFixed(3) on the wire.
    origin = 20037508.342789244
    result = []
    for i, value in enumerate(bounds):
        degrees = value / 10000
        if i % 2:
            degrees = math.log(math.tan((90 + degrees) * math.pi / 360)) / (math.pi / 180)
        meters = degrees * origin / 180
        result.append(str(Decimal.from_float(meters).quantize(Decimal("0.001"), ROUND_HALF_UP)))
    return ",".join(result)


def map_predicate(iteration, salt, scenario):
    if scenario == "equality":
        return "category = 'park'"
    unit = map_unit(iteration, salt ^ 0x243F6A88)
    if scenario == "range":
        low = math.floor(unit * 6000) * 10 - 19995
        return f"temperature BETWEEN {low / 1000:.3f} AND {(low + 10000) / 1000:.3f}"
    return f"feature_name LIKE 'feature_{math.floor(unit * 1000)}%'"


def planned_sample(server, track, scenario, iteration):
    """Reconstruct the entire synthetic request independently of the captured log."""
    require(server in ("honua", "geoserver") and track in TRACKS, "unknown point map server or track")
    if track == "wms-filtered":
        salt = {"equality": 0xA11, "range": 0xA12, "like": 0xA13}[scenario]
        width = 50000
    else:
        index, width = {"small": (1, 1000), "medium": (2, 50000), "large": (3, 300000)}[scenario]
        salt = (0x800 if track == "geoservices-export" else 0x700) + index
    bbox = map_bbox(iteration, salt, width, track == "wms-reprojection")
    if track == "geoservices-export":
        route = "/rest/services/default" if server == "honua" else "/geoserver/gsr/services/geobench"
        params = {"BBOX": bbox, "BBOXSR": "4326", "IMAGESR": "4326", "SIZE": "256,256"}
        target = (f"{route}/MapServer/export?bbox={bbox}&bboxSR=4326&imageSR=4326"
                  "&size=256,256&format=png&transparent=true&f=image")
    else:
        route, workspace = (("/ogc/services/default/wms", "default") if server == "honua"
                            else ("/geoserver/wms", "geobench"))
        crs = "EPSG:3857" if track == "wms-reprojection" else "CRS:84"
        params = {"BBOX": bbox, "CRS": crs, "WIDTH": "256", "HEIGHT": "256"}
        target = (f"{route}?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS={workspace}%3Abench_points"
                  f"&STYLES=&CRS={quote(crs)}&BBOX={bbox}&WIDTH=256&HEIGHT=256&FORMAT=image/png&TRANSPARENT=true")
        if track == "wms-filtered":
            params["CQL_FILTER"] = map_predicate(iteration, salt, scenario)
            # encodeURIComponent preserves quotes around CQL string literals.
            target += "&CQL_FILTER=" + quote(params["CQL_FILTER"], safe="'")
    return {"server": server, "track": track, "scenario": f"{scenario}_{TRACKS[track]}",
            "iteration": iteration, "params": params, "request_sha256": hashlib.sha256(target.encode()).hexdigest()}


def log_message(line, marker):
    record = unique_json(line, "k6 log")
    require(isinstance(record, dict) and isinstance(record.get("msg"), str)
            and record["msg"].startswith(marker), f"invalid {marker.strip()} log message")
    return record["msg"]


def log_payload(line, marker):
    return unique_json(log_message(line, marker)[len(marker):], marker.strip())


def standard(log, track, counts, server):
    suffix = TRACKS[track]
    require(counts, f"{log}: missing map request counts")
    expected = {}
    for name, count in counts.items():
        require(type(count) in (float, int) and int(count) == count and count > 0, "invalid map request count")
        count = int(count)
        expected[f"{name}_{suffix}"] = set(range(min(3, count))) | set(range(256, count, 256))
    cache = {}
    samples = {name: {} for name in counts}
    with log.open() as stream:
        for line in stream:
            if "POINT_MAP " not in line:
                continue
            if line.lstrip().startswith("{"):
                line = log_message(line, "POINT_MAP ")
                match = SAMPLE.fullmatch(line)
            else:
                match = SAMPLE.search(line)
            require(match and line.count("POINT_MAP ") == 1, f"{log}: malformed map sample")
            header = unique_json(base64.b64decode(match[1], validate=True), "point map header")
            scenario, iteration = header["scenario"], header["iteration"]
            require(type(iteration) is int and iteration in expected.get(scenario, ()),
                    f"{log}: unexpected or duplicate point map sample")
            expected[scenario].remove(iteration)
            name = scenario.removesuffix("_" + suffix)
            plan = planned_sample(server, track, name, iteration)
            require(header == plan, f"{log}: {scenario} sample {iteration}: point map request differs from plan")
            params = plan["params"]
            bounds = list(map(float, params["BBOX"].split(",")))
            try:
                samples[name][iteration] = verify_png(
                    {"sha256": match[2], "png": match[3]}, bounds, params.get("CRS", "CRS:84"),
                    params.get("CQL_FILTER", ""), cache)
            except ValueError as exc:
                raise ValueError(f"{log}: {scenario} sample {iteration}: {exc}") from exc
    absent = {name: len(expected[f"{name}_{suffix}"]) for name in counts}
    if any(absent.values()):
        raise MissingSamples(log, absent, samples={name: found for name, found in samples.items() if not absent[name]})
    return samples


def different_edge_coverage(a, b):
    return bool(a.solid_edge & ~b.possible_edge or b.solid_edge & ~a.possible_edge)


def edge_mismatches(honua, geoserver):
    """Compare matching requests only. Each log has already proved its full sample schedule."""
    require(honua.keys() == geoserver.keys(), "point map scenario mismatch")
    failures = {}
    for name, samples in honua.items():
        common = samples.keys() & geoserver[name].keys()
        require(common, f"{name}: no paired point map samples")
        for iteration in sorted(common):
            a, b = samples[iteration], geoserver[name][iteration]
            if different_edge_coverage(a, b):
                failures[name] = f"point map sample {iteration}: different coverage of symbols outside the map"
                break
    return failures


def renderer_preparation(log, requests, cache):
    receipts = []
    with log.open() as stream:
        for line in stream:
            if "RENDERER_PREPARATION " in line:
                receipts.append(log_payload(line, "RENDERER_PREPARATION "))
    maps = [request for request in requests.values() if request["operation"] == "GetMap"]
    require(len(receipts) == 1 and [r["id"] for r in receipts[0]] == [r["id"] for r in maps],
            f"{log}: incomplete renderer preparation")
    for entry, request in zip(receipts[0], maps):
        variants = entry["variants"]
        require(1 <= len(variants) <= 4 and len({v["sha256"] for v in variants}) == len(variants)
                and all(type(v["count"]) is int and v["count"] > 0 for v in variants)
                and sum(v["count"] for v in variants) == 256, f"{log}: invalid renderer warmup counts")
        for variant in variants:
            require(verify_png(variant, request["bbox"], request["crs"], "", cache).visible,
                    f"{log}: unexpectedly empty renderer warmup map")


def sustained(directory, manifest, attempts):
    corpus = unique_json((ROOT / "config/raster-corpus-v1.json").read_text(), "map corpus")
    require(manifest["corpus"] == corpus, "unexpected sustained map corpus")
    requests = {q["id"]: q for q in corpus["requests"]}
    # All preflights include the entire corpus. Only the selected requests in a
    # measurement window supply the image hashes checked by that timed scenario.
    windows = [("preflight", None, ()), ("pressure-probe", None, ())]
    for scenario in manifest["scenarios"]:
        selected = corpus["mixed"] if scenario.startswith("mixed:") else (scenario,)
        windows.append((f"{scenario}-warmup", scenario, ()))
        windows.append((f"{scenario}-measurement", scenario, selected))
    pairs = {}
    cache = {}
    for attempt in attempts:
        renderer_preparation(directory / attempt["id"] / "pressure-probe.log", requests, cache)
        for name, scenario, selected in windows:
            prefix = directory / attempt["id"] / name
            path = Path(f"{prefix}-preflight.json")
            rows = unique_json(path.read_text(), str(path))
            with Path(f"{prefix}.log").open() as stream:
                logged = []
                for line in stream:
                    if "PREFLIGHT " in line:
                        logged.append(log_payload(line, "PREFLIGHT "))
            require(logged == [rows], f"{path}: map preflight log mismatch")
            require([row["id"] for row in rows] == list(requests), f"{path}: missing point map preflight")
            for row in rows:
                request = requests[row["id"]]
                require(row["failure"] is None and row["operation"] == request["operation"]
                        and row["crs"] == request["crs"], f"{path}: invalid map preflight")
                if row["operation"] == "GetMap":
                    evidence = verify_png(row, request["bbox"], request["crs"], "", cache)
                    require(evidence.visible, f"{path}: unexpectedly empty map")
                    if row["id"] in selected:
                        pair = pairs.setdefault((attempt["repetition"], scenario, row["id"]), {})
                        require(attempt["server"] not in pair, f"{path}: duplicate point map measurement")
                        pair[attempt["server"]] = evidence
    failures = {}
    for (rep, scenario, request_id), pair in pairs.items():
        require(pair.keys() == {"honua", "geoserver"}, f"pair {rep}: {scenario}: unpaired map {request_id}")
        if different_edge_coverage(pair["honua"], pair["geoserver"]):
            failures.setdefault(scenario, []).append(
                f"pair {rep}: {request_id}: different coverage of symbols outside the map")
    return failures
