"""Compare public point payloads and HTTP validators for a disposable source layer."""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE = os.environ["HONUA_URL"]
FIELDS = ["objectid", "id", "amount", "observed_at", "note", "category", "secret_marker"]
IDS = ["007-alpha", "σ-042"]
AMOUNT = "12345678901234567890123.0123456789"
SELECTION = ["id", "amount", "observed_at", "note"]


def require(condition, details):
    if not condition:
        raise ValueError(details)


def request(path, method="GET", body=None, headers=None):
    req = Request(BASE + path, method=method, headers=headers or {})
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(body).encode()
    try:
        response = urlopen(req, timeout=30)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


def admin(method, path, body=None):
    status, _, payload = request("/api/v1/admin" + path, method, body, {"X-API-Key": "GeoBench-Admin-Key-2026!"})
    require(200 <= status < 300, (method, path, status, payload))
    return json.loads(payload)["data"] if payload else None


def sql(query):
    command = ["docker", "compose", "--profile", "honua", "exec", "-T", "postgis-honua",
               "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "geobench", "-d", "geobench"]
    result = subprocess.run(command, input=query, capture_output=True, text=True, check=False)
    require(result.returncode == 0, result.stderr)
    return result.stdout


def store(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def configure_public_id():
    # The publish API takes the integer storage PK. The OGC public key is a
    # separate logical field in this intentionally synthetic metadata fixture.
    relation = "honua.metadata_v2_snapshots s JOIN honua.metadata_v2_current c USING(environment,revision)"
    graph = json.loads(sql(f"SELECT s.document FROM {relation};"))
    edited = []
    for key in ("resources", "objects"):
        for resource in graph.get(key, []):
            fields = {field["name"]: field for field in resource.get("schemaFields", [])}
            if not set(FIELDS).issubset(fields):
                continue
            roles = fields["objectid"]["semanticRoles"]
            require("id.primary" in roles, (key, fields["objectid"]))
            roles.remove("id.primary")
            fields["id"].setdefault("semanticRoles", []).append("id.primary")
            edited.append(key)
    require(edited, "Expected an edge_points schema in graph objects or resources")
    payload = base64.b64encode(json.dumps(graph).encode()).decode()
    sql(f"""UPDATE honua.metadata_v2_snapshots s SET document=convert_from(decode('{payload}', 'base64'), 'UTF8')::jsonb
            FROM honua.metadata_v2_current c WHERE (s.environment,s.revision)=(c.environment,c.revision);""")
    return edited


def setup(out):
    connection = admin("POST", "/connections", {
        "name": "edge-fixture", "host": "postgis-honua", "port": 5432, "databaseName": "geobench",
        "username": "geobench", "password": "geobench_pass", "sslRequired": False, "sslMode": "Disable"
    })["connectionId"]
    layers = f"/connections/{connection}/layers"
    result = admin("POST", layers, {
        "schema": "public", "table": "edge_points", "layerName": "edge_points", "geometryColumn": "geom",
        "geometryType": "Point", "srid": 4326, "primaryKey": "objectid", "fields": FIELDS,
        "serviceName": "default", "enabled": True, "exactTypes": True
    })
    job = result.get("jobId")
    for _ in range(120):
        layer_id = result.get("storageLayerId") or result.get("layerId")
        if layer_id:
            break
        require(job and result.get("status") in (None, "Queued", "Processing"), result)
        time.sleep(1)
        result = admin("GET", f"{layers}/jobs/{job}")
    require(layer_id, result)
    admin("PUT", "/services/default/access-policy", {"allowAnonymous": True, "allowAnonymousWrite": False})
    admin("PUT", f"/metadata/layers/{layer_id}/fields", {"fields": [
        {"name": "amount", "alias": "Exact amount"}, {"name": "secret_marker", "hidden": True}
    ]})
    config = admin("GET", f"/metadata/layers/{layer_id}/fields")
    fields = {f["name"]: f for f in config["fields"]}
    require(fields["amount"]["alias"] == "Exact amount" and fields["secret_marker"]["hidden"], config)
    store(out / "fixture.json", {"layer_id": layer_id, "logical_id_graph_keys": configure_public_id(),
                                 "display_alias": fields["amount"]["alias"], "hidden_field": "secret_marker"})


def check_page(document, case):
    projected = case.endswith("_projected")
    raw_bbox = case in ("bbox", "bbox_all")
    ids = [IDS[0], "outside", IDS[1]] if case == "bbox_all" else IDS
    coordinates = {IDS[0]: [-157.85, 21.3], IDS[1]: [-157.75, 21.25], "outside": [10, 10]}
    require(document["type"] == "FeatureCollection" and document["numberReturned"] == len(ids), document)
    features = document["features"]
    require([f.get("id") for f in features] == ids, features)
    for feature in features:
        xy = coordinates[feature["id"]]
        require(feature["type"] == "Feature" and feature["geometry"] == {"type": "Point", "coordinates": xy}, feature)
        properties = feature["properties"]
        public_id = feature["id"]
        require("secret_marker" not in properties and "Exact amount" not in properties, feature)
        require("id" not in properties if raw_bbox else properties["id"] == public_id, feature)
        if projected:
            require(set(properties) == set(SELECTION), feature)
        else:
            require(properties["category"] == ("other" if public_id == "outside" else "edge"), feature)
    by_id = {feature["id"]: feature["properties"] for feature in features}
    left, right = (by_id[public_id] for public_id in IDS)
    require(left["amount"] == (AMOUNT if raw_bbox else float(AMOUNT)) and right["amount"] is None, features)
    require(left["note"] is None and right["note"] == 'a "quote" & ü', features)
    require(datetime.fromisoformat(left["observed_at"]) == datetime.fromisoformat("2023-07-01T08:30:00.123456+00:00")
            and right["observed_at"] is None, features)
    if case == "bbox_all":
        third = by_id["outside"]
        require(isinstance(third["amount"], str) and Decimal(third["amount"]) == Decimal("-4.125"), third)
        require(datetime.fromisoformat(third["observed_at"]) == datetime.fromisoformat("2024-02-01T00:00:01+00:00")
                and third["note"] == "excluded", third)


def capture(out, arm):
    fixture = json.loads((out / "fixture.json").read_text())
    layer = fixture["layer_id"]
    summary = {"display_alias": fixture["display_alias"], "hidden_field": fixture["hidden_field"], "queries": {}}
    summary["environment"] = os.environ["PERF_HTTP_ENVIRONMENT"]
    summary["key_provider"] = os.environ["PERF_KEY_PROVIDER"]
    for name, query, projections in [
        ("bbox", {"bbox": "-158,21,-157,22"}, (False, True)),
        ("cql", {"filter": "category = 'edge'", "filter-lang": "cql2-text"}, (False, True)),
        ("bbox_all", {"bbox": "-159,9,11,22"}, (False,)),
    ]:
        for projected in projections:
            case = name + ("_projected" if projected else "")
            params = {"f": "json", "limit": 100, **query}
            if projected:
                params["properties"] = ",".join(SELECTION)
            path = f"/ogc/features/collections/{layer}/items?" + urlencode(params)
            exchanges = []
            for _ in range(2):
                status, headers, raw = request(path)
                tag = headers.get("ETag")
                entry = {"status": status, "etag": tag, "media_type": headers.get("Content-Type"),
                         "body": json.loads(raw) if raw else None}
                if status == 200:
                    # Retain the exact decimal spelling independently of Python's binary64 parser.
                    lexical = json.loads(raw, parse_float=str)
                    entry["first_amount_token_value"] = str(lexical["features"][0]["properties"]["amount"])
                    stable_bytes, count = re.subn(rb'("timeStamp"\s*:\s*)"[^"]+"', rb'\1""', raw)
                    require(count == 1, "Expected exactly one collection timestamp")
                    entry["wire_sha256_excluding_timestamp"] = hashlib.sha256(stable_bytes).hexdigest()
                exchanges.append(entry)
                if tag:
                    conditional, _, body = request(path, headers={"If-None-Match": tag})
                    exchanges.append({"status": conditional, "conditional_body_length": len(body)})
            summary["queries"][case] = exchanges
    publish = Path(os.environ["PERF_PUBLISH"])
    hashes = {name: hashlib.sha256((publish / name).read_bytes()).hexdigest()
              for name in ("Honua.Server.dll", "Honua.Protocols.OgcApi.dll", "Honua.Postgres.dll")}
    store(out / f"{arm}.json", {"assembly_sha256": hashes, "results": summary})


def compare(out):
    arms = {a: json.loads((out / f"{a}.json").read_text()) for a in ["baseline", "candidate"]}
    wire_hashes = {}
    for arm, data in arms.items():
        for case, exchanges in data["results"]["queries"].items():
            statuses = [x["status"] for x in exchanges]
            require(statuses == [200, 304, 200, 304], (arm, case, exchanges))
            for conditional in exchanges[1::2]:
                require(conditional["conditional_body_length"] == 0, (arm, case, conditional))
            first, second = exchanges[::2]
            for exchange in (first, second):
                page = exchange["body"]
                require(exchange["media_type"].split(";")[0] == "application/json", (arm, case, exchange["media_type"]))
                require(exchange["etag"].startswith('W/"') and exchange["etag"].endswith('"'), (arm, case, exchange["etag"]))
                require(exchange["first_amount_token_value"] == AMOUNT, (arm, case, exchange["first_amount_token_value"]))
                require(page.pop("timeStamp", None), (arm, case, page))
                check_page(page, case)
            require(first == second, (arm, case, first, second))
            wire_hashes.setdefault(case, {})[arm] = first.pop("wire_sha256_excluding_timestamp")
            data["results"]["queries"][case] = {**first, "statuses": statuses}
    base = arms["baseline"]["results"]
    require(base == arms["candidate"]["results"], "Baseline and candidate differ; inspect arm JSON files")
    for case, query in base["queries"].items():
        require(wire_hashes[case]["baseline"] == wire_hashes[case]["candidate"], (case, wire_hashes[case]))
        features = query.pop("body")["features"]
        left, right = [f["properties"] for f in features[:2]]
        query["first_amount_json_type"] = "string" if isinstance(left["amount"], str) else "number"
        query["first_observed_at"] = left["observed_at"]
        query["second_note"] = right["note"]
        query["features"] = [{
            "id": f["id"],
            "geometry": f["geometry"],
            "property_names": sorted(f["properties"]),
            "null_properties": sorted(name for name, value in f["properties"].items() if value is None),
        } for f in features]
        query["wire_sha256_excluding_timestamp"] = wire_hashes[case]
    store(out / "http-edge-results.json", {"assembly_sha256": {a: data["assembly_sha256"] for a, data in arms.items()},
                                          "semantic_results_identical_between_arms": True, **base})


if __name__ == "__main__":
    action = sys.argv[1]
    output = Path(sys.argv[2])
    if action == "setup":
        setup(output)
    elif action == "capture":
        capture(output, sys.argv[3])
    elif action == "compare":
        compare(output)
    else:
        raise SystemExit(f"Unknown action {action}")
