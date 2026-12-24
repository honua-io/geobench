"""Decode the benchmark's single-layer point MVTs and compare with the COPY source.

The wire reader intentionally accepts just the vector_tile.proto fields used
by these two encoders. Replay does not depend on a renderer or GIS library.
"""

import math
import struct
from datetime import UTC, datetime
from functools import lru_cache

import point_map_evidence as points
from point_map_evidence import require
from tile_evidence import MAX_BODY, products

EXTENT = 4096
BUFFER = 108
METATILE_BUFFER = 96
LAYER = {"honua": "layer", "geoserver": "bench_points"}
ATTRIBUTES = ("feature_name", "category", "status", "priority", "temperature", "population",
              "created_at", "updated_at", "country_code", "description")


def varint(data, pos):
    value = 0
    for shift in range(0, 64, 7):
        require(pos < len(data), "truncated MVT varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            require(value < 2**64, "MVT varint overflow")
            return value, pos
    raise ValueError("unterminated MVT varint")


def message(data, types, repeated=None):
    """Read a fixed schema. Bound counts before allocating arrays for repeated fields."""
    limits = repeated or {}
    out = {number: [] for number in limits}
    pos = 0
    while pos < len(data):
        tag, pos = varint(data, pos)
        number, wire = divmod(tag, 8)
        require(types.get(number) == wire, "unexpected MVT field or wire type")
        if wire == 0:
            value, pos = varint(data, pos)
        else:
            if wire == 2:
                size, pos = varint(data, pos)
            else:
                size = 8 if wire == 1 else 4
            require(pos + size <= len(data), "truncated MVT field")
            value = data[pos:pos + size]
            pos += size
        if number in limits:
            require(len(out[number]) < limits[number], "too many MVT fields")
            out[number].append(value)
        else:
            require(number not in out, "duplicate MVT field")
            out[number] = value
    return out


def packed(data, count):
    pos = 0
    values = []
    for _ in range(count):
        value, pos = varint(data, pos)
        values.append(value)
    require(pos == len(data), "unexpected packed MVT value count")
    return values


def zigzag(value):
    return (value >> 1) ^ -(value & 1)


def scalar(data):
    value = message(data, {1: 2, 2: 5, 3: 1, 4: 0, 5: 0, 6: 0})
    require(len(value) == 1, "malformed MVT value")
    kind, raw = value.popitem()
    if kind == 1:
        return raw.decode()
    if kind in (2, 3):
        number, = struct.unpack("<f" if kind == 2 else "<d", raw)
        require(math.isfinite(number), "non-finite MVT value")
        return number
    if kind == 6:
        return zigzag(raw)
    if kind == 4 and raw >= 2**63:
        return raw - 2**64
    return raw


def decoded(body, server):
    require(0 < len(body) <= MAX_BODY, "invalid MVT size")
    root = message(body, {3: 2})
    require(3 in root, "missing MVT layer")
    layer = message(root[3], {1: 2, 2: 2, 3: 2, 4: 2, 5: 0, 15: 0}, {2: 20_000, 3: 12, 4: 240_000})
    require(layer.get(1) == LAYER[server].encode() and layer.get(15) == 2
            and layer.get(5, EXTENT) == EXTENT and layer[2], "wrong or empty MVT layer")
    keys = [raw.decode() for raw in layer[3]]
    expected = {"id", *ATTRIBUTES}
    if server == "honua":
        expected.add("objectid")
    require(len(keys) == len(expected) and set(keys) == expected, "incorrect MVT source fields")
    values = [scalar(raw) for raw in layer[4]]
    for raw in layer[2]:
        feature = message(raw, {1: 0, 2: 2, 3: 0, 4: 2})
        require(feature.get(3) == 1 and 2 in feature and 4 in feature, "expected an attributed MVT point")
        command, x, y = packed(feature[4], 3)
        require(command == 9, "expected a single MVT MoveTo")
        props = {}
        tags = iter(packed(feature[2], 2 * len(keys)))
        for key, value in zip(tags, tags, strict=True):
            require(key < len(keys) and value < len(values) and keys[key] not in props, "invalid MVT tags")
            props[keys[key]] = values[value]
        fid = props["id"]
        require(type(fid) is int and fid > 0 and feature.get(1, 0) == (0 if server == "honua" else fid)
                and type(props.get("objectid", fid)) is int and props.get("objectid", fid) == fid,
                "inconsistent MVT identity")
        yield fid, zigzag(x), zigzag(y), props


def margin(x, y):
    """Distance outside the tile, in the Chebyshev metric used by a rectangular buffer."""
    return max(-x, -y, x - EXTENT, y - EXTENT)


def buffer_margin(server, tile, x, y):
    """Signed distance to the applicable clip boundary in MVT extent units."""
    if server == "honua":
        return margin(x, y) - BUFFER
    # GWC clips its 4x4 metatile before slicing out each tile. The 96-unit
    # metatile buffer cuts short the 108-unit encoder buffer on outer edges.
    _, col, row = tile
    boundaries = (col % 4 == 0, row % 4 == 0, col % 4 == 3, row % 4 == 3)
    distances = (-x, -y, x - EXTENT, y - EXTENT)
    return max(d - (METATILE_BUFFER if outer else BUFFER)
               for d, outer in zip(distances, boundaries, strict=True))


@lru_cache(maxsize=1)
def fixture():
    tiles = {tile: {} for level in ("z4", "z8", "z12", "z14")
             for tile in products("mvt-tiles", level).values()}
    limit = BUFFER
    count = 0
    for count, fields in enumerate(points.fixture_rows(), 1):
        require(fields[0] == f"feature_{count}", "unexpected MVT source order")
        lon, lat = map(float, fields[-1].split("(")[1].rstrip(")").split())
        gx = (lon + 180) / 360
        gy = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2
        for (z, col, row), entries in tiles.items():
            x = (gx * (1 << z) - col) * EXTENT
            if -limit <= x <= EXTENT + limit:
                y = (gy * (1 << z) - row) * EXTENT
                if -limit <= y <= EXTENT + limit:
                    entries[count] = (x, y, fields[:-1])
    require(count == 100_000 and all(tiles.values()), "unexpected MVT source fixture")
    return tiles


def matches(key, actual, source):
    if key in ("priority", "population"):
        return type(actual) is int and actual == int(source)
    if key == "temperature":
        # Both IEEE single and double precision represent the two-decimal source.
        value = float(source)
        single, = struct.unpack("<f", struct.pack("<f", value))
        return type(actual) in (float, int) and actual in (value, single)
    if key in ("created_at", "updated_at"):
        if not isinstance(actual, str):
            return False
        stamp = datetime.fromisoformat(actual)
        if stamp.tzinfo is None:  # GeoServer uses SQL timestamps in this UTC deployment.
            stamp = stamp.replace(tzinfo=UTC)
        return stamp == datetime.fromisoformat(source)
    return actual == source


def verify_mvt(body, server, tile):
    expected = fixture()[tile]
    seen = set()
    for fid, x, y, props in decoded(body, server):
        require(fid in expected and fid not in seen, f"unexpected or duplicate MVT feature {fid}")
        seen.add(fid)
        px, py, fields = expected[fid]
        require(buffer_margin(server, tile, px, py) <= 0
                and abs(x - px) <= 0.500001 and abs(y - py) <= 0.500001,
                f"incorrect MVT position for feature {fid}")
        for key, source in zip(ATTRIBUTES, fields, strict=True):
            require(matches(key, props[key], source), f"incorrect MVT {key} for feature {fid}")
    # Both servers clip before quantization. Use the unrounded source
    # coordinates for membership even when a point rounds onto the boundary.
    missing = sum(fid not in seen and buffer_margin(server, tile, x, y) <= 0
                  for fid, (x, y, _) in expected.items())
    require(not missing, f"missing {missing} MVT fixture points")
