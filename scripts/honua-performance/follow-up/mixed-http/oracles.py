"""Check fixture semantics and fingerprint complete HTTP representations."""

import hashlib
import json
import re
import struct
import xml.etree.ElementTree as ET
import zlib


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def wire_digest(case, body):
    if case.name == "complex_page":
        body = re.sub(rb'"timeStamp"\s*:\s*"[^"]*"', b'"timeStamp":""', body, count=1)
    if case.name in ("wfs_attributes", "control_wfs_geometry"):
        body = re.sub(rb'\btimeStamp="[^"]*"', b'timeStamp=""', body, count=1)
    return digest(body)


def varint(data, pos):
    num = 0
    for shift in range(0, 70, 7):
        require(pos < len(data), "truncated varint")
        byte = data[pos]
        pos += 1
        require(shift != 63 or byte <= 1, "protobuf varint exceeds 64 bits")
        num |= (byte & 127) << shift
        if byte < 128:
            return num, pos
    raise ValueError("invalid varint")


def fields(data):
    pos = 0
    while pos < len(data):
        tag, pos = varint(data, pos)
        number, wire = tag >> 3, tag & 7
        require(number and wire in (0, 1, 2, 5), "invalid protobuf tag")
        if wire == 0:
            val, pos = varint(data, pos)
        else:
            if wire == 2:
                length, pos = varint(data, pos)
            else:
                length = 8 if wire == 1 else 4
            require(pos + length <= len(data), "truncated protobuf field")
            val = data[pos:pos + length]
            pos += length
        yield number, val


def check_pbf(data, fixture):
    result = dict(fields(dict(fields(data))[2]))[1]
    header = dict(fields(result))
    require(header.get(7, 0) == 0 and not header.get(10) and not header.get(11), "expected XY point PBF")
    names = [dict(fields(value))[1].decode() for number, value in fields(result) if number == 13]
    require(fixture["name_field"] in names, f"missing projected field in {names}")
    features = [value for number, value in fields(result) if number == 15]
    require(len(features) == 128, f"expected 128 PBF features, got {len(features)}")
    for feature in features:
        parts = dict(fields(feature))
        packed = dict(fields(parts[2]))[3]
        _, pos = varint(packed, 0)
        _, pos = varint(packed, pos)
        require(pos == len(packed) and 1 in parts, "expected two ordinates and feature attributes")
    return {"points": len(features), "fields": names}


def check_png(body):
    require(body.startswith(b"\x89PNG\r\n\x1a\n"), "missing PNG signature")
    pos, data = 8, bytearray()
    layout = None
    while pos < len(body):
        require(pos + 12 <= len(body), "truncated PNG header")
        size, tag = struct.unpack_from(">I4s", body, pos)
        chunk = body[pos + 8:pos + 8 + size]
        require(pos + size + 12 <= len(body), "truncated PNG chunk")
        checksum = struct.unpack_from(">I", body, pos + 8 + size)[0]
        require(zlib.crc32(tag + chunk) == checksum, "invalid PNG checksum")
        if tag == b"IHDR":
            require(size == 13 and layout is None, "unexpected PNG header")
            layout = struct.unpack(">IIBBBBB", chunk)
        elif tag == b"IDAT":
            data.extend(chunk)
        pos += 12 + size
    require(layout is not None, "missing PNG header")
    width, height, depth, color, method, filtering, interlace = layout
    require((width, height, depth, method, filtering, interlace) == (128, 128, 8, 0, 0, 0), "unexpected PNG layout")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    raw = zlib.decompress(data)
    stride = width * channels
    require(len(raw) == height * (stride + 1), "unexpected PNG data length")
    previous = bytes(stride)
    colors = set()
    pixels = bytearray()
    for start in range(0, len(raw), stride + 1):
        mode = raw[start]
        require(mode <= 4, "invalid PNG filter")
        row = bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            a = row[i - channels] if i >= channels else 0
            b = previous[i]
            c = previous[i - channels] if i >= channels else 0
            if mode == 4:
                p = a + b - c
                guess = min((a, b, c), key=lambda value: abs(p - value))
            else:
                guess = (0, a, b, (a + b) // 2)[mode]
            row[i] = (row[i] + guess) & 255
        colors.update(bytes(row[i:i + channels]) for i in range(0, stride, channels))
        pixels.extend(row)
        previous = row
    require(len(colors) > 1, "WMS map is blank")
    return {"width": width, "height": height, "colors": len(colors), "pixels_sha256": digest(pixels)}


def local(tag):
    return tag.rsplit("}", 1)[-1]


def inspect(case, body, f):
    name = case.name
    if case.kind == "png":
        return digest(body), check_png(body)
    if case.kind == "pbf":
        return digest(body), check_pbf(body, f)
    if case.kind == "conditional":
        require(not body, "304 body must be empty")
        return digest(body), {"bytes": 0}
    if case.kind == "xml":
        doc = ET.fromstring(body)
        tags = [local(e.tag) for e in doc.iter()]
        if name == "control_item_gml":
            require("Point" in tags and "pos" in tags, "GML item did not contain a point")
            shape = {"geometry": "Point"}
        else:
            require(local(doc.tag) == "FeatureCollection", "expected a WFS FeatureCollection")
            doc.attrib.pop("timeStamp", None)
            members = [e for e in doc if local(e.tag) == "member"]
            require(len(members) == 8, f"expected eight WFS members, got {len(members)}")
            require(int(doc.attrib["numberMatched"]) == f["polygon_count"] and int(doc.attrib["numberReturned"]) == 8,
                    "incorrect WFS page counts")
            for expected_id, member in enumerate(members, 1):
                require(len(member) == 1, "expected one feature in each member")
                feature = member[0]
                feature_id = feature.attrib["{http://www.opengis.net/gml/3.2}id"]
                require(feature_id.endswith(f".{expected_id}"), "unexpected WFS feature ID or order")
                require(any(local(e.tag) == f["name_field"] and e.text == f"polygon-{expected_id}" for e in feature),
                        "incorrect WFS feature name")
                if name == "wfs_attributes":
                    require([local(e.tag) for e in feature] == [f["name_field"]], "incorrect WFS field projection")
                geom = any(local(e.tag) in ("Polygon", "Surface", "MultiPolygon", "MultiSurface") for e in feature.iter())
                require(geom == (name == "control_wfs_geometry"), f"unexpected WFS geometry in {name}")
            shape = {"members": len(members), "geometry": name == "control_wfs_geometry"}
        return digest(ET.canonicalize(ET.tostring(doc)).encode()), shape

    obj = json.loads(body)
    require(isinstance(obj, dict) and "error" not in obj, f"expected success response, got {str(obj)[:220]}")
    key, label = f["id_field"], f["name_field"]
    if name == "native_item":
        require(str(obj["id"]) == str(f["native_id"]) and obj["geometry"]["type"] == "Point", "wrong native item")
        require(len(obj["geometry"]["coordinates"]) == 2 and obj["properties"][label], "expected named XY point")
        shape = {"id": obj["id"], "coordinates": obj["geometry"]["coordinates"]}
    elif name == "complex_page":
        obj.pop("timeStamp", None)
        rows = obj["features"]
        require(len(rows) == 8 and len({r["id"] for r in rows}) == 8, "expected eight distinct polygons")
        for offset, row in enumerate(rows):
            require(row["id"] == f["encoded_first_id"] + offset and row["properties"] == {label: f"polygon-{offset + 1}"},
                    "wrong polygon page order or attribute projection")
            geometry = row["geometry"]
            require(geometry["type"] in ("Polygon", "MultiPolygon") and row["properties"][label], "expected named polygon")
            coords = geometry["coordinates"]
            ring = coords[0] if geometry["type"] == "Polygon" else coords[0][0]
            require(len(ring) == f["polygon_ring_vertices"] and ring[0] == ring[-1], "unexpected polygon ring")
        shape = {"polygons": len(rows), "vertices_per_ring": f["polygon_ring_vertices"]}
    elif name in ("attributes", "control_attributes_geometry"):
        rows = obj["features"]
        ids = [row["attributes"][key] for row in rows]
        expect_geometry = name == "control_attributes_geometry"
        require(ids == list(range(1, 17)), "wrong FeatureServer rows or order")
        for row in rows:
            require(bool(row["attributes"][label]) and bool((row.get("geometry") or {}).get("rings")) == expect_geometry,
                    "unexpected FeatureServer attributes or geometry")
        shape = {"features": len(rows), "geometry": expect_geometry}
    elif name == "estimates":
        extent = obj["extent"]
        require(obj["count"] == f["polygon_count"] and extent["xmin"] < extent["xmax"] and extent["ymin"] < extent["ymax"],
                "unexpected feature count or empty extent")
        shape = {"count": obj["count"], "extent": extent}
    elif name == "raster_samples":
        rows = obj["samples"]
        require(len(rows) == len(f["sample_points"]), "unexpected raster sample count")
        for row, coords, bands in zip(rows, f["sample_points"], f["sample_bands"]):
            require([row["location"]["x"], row["location"]["y"]] == coords, "unexpected sample location")
            require([row["attributes"][f"Band_{i}"] for i in range(1, len(bands) + 1)] == bands, "wrong sampled bands")
        shape = {"samples": len(rows), "bands": f["sample_bands"]}
    elif name == "raster_identify":
        props, bands = obj["properties"], f["sample_bands"][0]
        require(props["HasData"] and props["BandCount"] == len(bands), "missing identify pixel")
        require([props[f"Band_{i}"] for i in range(1, len(bands) + 1)] == bands, "wrong identify values")
        shape = {"bands": bands}
    else:
        raise ValueError(f"unknown case {name}")
    return digest(canonical(obj)), shape
