"""Publish the three fixture tables and check distinct real HTTP MVT responses on an isolated server."""

import argparse
import hashlib
import json
import time
import urllib.error
import urllib.request

CASES = {"tile_points_fit": (10000, "Point"), "tile_points_dense": (30000, "Point"), "tile_lines": (1000, "LineString")}


def request(url, method="GET", data=None, key=None):
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(), headers=headers,
                                 method=method)
    try:
        response = urllib.request.urlopen(req, timeout=300)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.headers.get_content_type(), response.read()


def layers(host, key):
    def api(path, method="GET", data=None):
        status, _, body = request(host + "/api/v1/admin" + path, method, data, key)
        if status >= 300:
            raise RuntimeError(f"{method} {path} returned {status}: {body[:512]!r}")
        return json.loads(body) if body else {}

    current = api("/connections")["data"]
    connection = next((row["connectionId"] for row in current if row["name"] == "mvt-proof"), None)
    if connection is None:
        connection = api("/connections", "POST", {
            "name": "mvt-proof", "host": "postgis-honua", "port": 5432, "databaseName": "geobench",
            "username": "geobench", "password": "geobench_pass", "sslRequired": False, "sslMode": "Disable",
        })["data"]["connectionId"]
    base = f"/connections/{connection}/layers"
    existing = api(base + "?serviceName=default")["data"]
    rows = existing if isinstance(existing, list) else existing["items"]
    ids = {row["layerName"]: row.get("storageLayerId", row.get("layerId")) for row in rows}
    for name, (_, geometry) in CASES.items():
        if name in ids:
            continue
        result = api(base, "POST", {"schema": "public", "table": name, "layerName": name, "geometryColumn": "geom",
                                    "geometryType": geometry, "srid": 4326, "primaryKey": "id", "fields": ["id", "label"],
                                    "serviceName": "default", "enabled": True})["data"]
        if "jobId" in result:
            job_id = result["jobId"]
            for _ in range(150):
                result = api(base + "/jobs/" + job_id)["data"]
                if result["status"] == "Completed":
                    break
                if result["status"] not in {"Queued", "Processing"}:
                    raise RuntimeError(result)
                time.sleep(1)
            else:
                raise TimeoutError(f"publication of {name} did not finish")
        ids[name] = result.get("storageLayerId", result.get("layerId"))
    api("/services/default/access-policy", "PUT", {"allowAnonymous": True, "allowAnonymousWrite": False})
    api("/cache/invalidate", "POST", {"scope": "all"})
    return ids


def varint(data, offset):
    result = 0
    for shift in range(0, 70, 7):
        value = data[offset]
        offset += 1
        result |= (value & 127) << shift
        if value < 128:
            return result, offset
    raise ValueError("invalid protobuf varint")


def fields(data):
    offset = 0
    while offset < len(data):
        tag, offset = varint(data, offset)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            value, offset = varint(data, offset)
        elif wire == 2:
            size, offset = varint(data, offset)
            value = data[offset:offset + size]
            offset += size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value = data[offset:offset + size]
            offset += size
        else:
            raise ValueError("invalid protobuf wire type")
        yield field, value


def unpack(data):
    offset = 0
    values = []
    while offset < len(data):
        value, offset = varint(data, offset)
        values.append(value)
    return values


def decode(data):
    tile_layer, = [value for field, value in fields(data) if field == 3]
    layer = list(fields(tile_layer))
    keys = [v.decode() for f, v in layer if f == 3]
    values = [next(fields(v))[1] for f, v in layer if f == 4]
    identifiers = []
    vertices = 0
    for field, value in layer:
        if field != 2:
            continue
        feature = dict(fields(value))
        tags = unpack(feature[2])
        attrs = {keys[k]: values[v] for k, v in zip(tags[::2], tags[1::2])}
        identifiers.append(int(attrs["objectid"]))
        commands = unpack(feature[4])
        index = 0
        while index < len(commands):
            command = commands[index] & 7
            count = commands[index] >> 3
            index += 1
            if command in (1, 2):
                vertices += count
                index += count * 2
            elif command != 7:
                raise ValueError("invalid MVT command")
        if index != len(commands):
            raise ValueError("invalid MVT command length")
    return identifiers, vertices, keys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--budget", type=int, required=True)
    parser.add_argument("--admin-key", default="GeoBench-Admin-Key-2026!")
    args = parser.parse_args()
    ids = layers(args.url, args.admin_key)
    results = []
    for name, (count, kind) in CASES.items():
        path = f"/ogc/tiles/collections/{ids[name]}/tiles/WebMercatorQuad/14/8192/8192?f=mvt"
        start = time.perf_counter()
        status, mime, body = request(args.url + path)
        ms = (time.perf_counter() - start) * 1000
        row = {"case": name, "path": path, "status": status, "mime": mime, "bytes": len(body), "ms": round(ms, 2)}
        if name == "tile_points_dense" and args.budget == 512000:
            if status != 413 or mime != "application/problem+json":
                raise ValueError(f"expected explicit 413: {row}, {body[:160]!r}")
            problem = json.loads(body)
            if problem["status"] != 413 or "MaxTileSize" not in problem["detail"]:
                raise ValueError("expected a tile budget problem")
            row["error"] = {key: problem[key] for key in ("status", "title", "detail")}
        else:
            if status != 200 or "mapbox-vector-tile" not in mime or len(body) > args.budget:
                raise ValueError(f"expected MVT under budget: {row}, {body[:160]!r}")
            identifiers, vertices, keys = decode(body)
            if sorted(identifiers) != list(range(1, count + 1)):
                raise ValueError(f"{name} returned incorrect IDs")
            expected_keys = {"objectid"} if args.budget == 512000 else {"objectid", "id", "label"}
            if set(keys) != expected_keys:
                raise ValueError(f"{name} returned unexpected property keys: {keys}")
            if kind == "Point" and vertices != count:
                raise ValueError(f"{name} returned unexpected point vertex count: {vertices}")
            if kind == "LineString" and not (vertices == 320000 if args.budget > 512000 else count*2 <= vertices < 320000):
                raise ValueError(f"unexpected line vertex count: {vertices}")
            row.update({"feature_count": count, "all_ids_verified": True, "vertices": vertices, "property_keys": keys,
                        "sha256": hashlib.sha256(body).hexdigest()})
        results.append(row)
    print(json.dumps({"budget_bytes": args.budget, "requests": results}, indent=2))


if __name__ == "__main__":
    main()
