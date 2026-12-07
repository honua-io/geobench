"""Four-client loopback diagnostic for guarded native export on a checksummed coverage."""

import argparse
import hashlib
import importlib
import itertools
import json
import os
import platform
import statistics
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import urlopen

import numpy as np
import rasterio
from rasterio.io import MemoryFile
from rasterio.windows import Window

bridge = importlib.import_module("replay-honua-raster-bridge")
replay = bridge.replay
PRODUCTS = ("cog-export/native256", "wcs/native256")
HONUA = {"baseline": "5703941523ba8a326a1ed1b68f87faf655355110",
         "candidate": "6bd8c955089a7dfebf3bf0692c435a55800b48b1"}
GEO_IMAGE = "sha256:8e483fe8f774bedc815e114b5a6546fdf123e3a004ef18e3a4466bbd65ccdae1"


def installed_hashes(container, directory):
    files = {}
    with subprocess.Popen(["docker", "cp", f"{container}:{directory}/.", "-"], stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|*") as archive:
            for member in archive:
                if member.isfile():
                    with archive.extractfile(member) as binary:
                        files[str(Path(member.name))] = hashlib.file_digest(binary, "sha256").hexdigest()
        if process.wait():
            raise ValueError(f"could not read {directory} from {container}")
    return files


def verify_installed_releases(args):
    receipts = {}
    runtimes = {}
    for arm in HONUA:
        publish = getattr(args, f"{arm}_publish")
        expected = {}
        for path in publish.rglob("*"):
            if path.is_file():
                with path.open("rb") as binary:
                    expected[str(path.relative_to(publish))] = hashlib.file_digest(binary, "sha256").hexdigest()
        container = getattr(args, f"{arm}_container")
        installed = installed_hashes(container, "/candidate")
        runtimes[arm] = installed_hashes(container, "/usr/share/dotnet")
        if "Honua.Postgres.dll" not in installed or expected != installed:
            raise ValueError(f"installed {arm} release differs from the source build")
        receipts[arm] = installed
    baseline, candidate = receipts.values()
    if (baseline.keys() != candidate.keys() or baseline["Honua.Postgres.dll"] == candidate["Honua.Postgres.dll"] or
            any(baseline[k] != candidate[k] for k in baseline if not k.startswith("Honua."))):
        raise ValueError("different dependencies, file inventories, or identical raster assembly")
    if "dotnet" not in runtimes["baseline"] or runtimes["baseline"] != runtimes["candidate"]:
        raise ValueError("different .NET runtimes")
    return {"applications": receipts, "shared_runtime": runtimes["baseline"]}


def resources(args):
    snapshots = {}
    for arm, revision in HONUA.items():
        names = {"honua": getattr(args, f"{arm}_container"), "honua-db": args.db,
                 "geoserver": args.geoserver_container, "geoserver-db": args.geoserver_db}
        snapshot = replay.resource_snapshot(names)
        errors = replay.resource_errors(snapshot)
        image = json.loads(subprocess.check_output(
            ["docker", "image", "inspect", f"geobench/honua-raster-http:{revision}"]))[0]
        if (image["Config"]["Labels"]["org.opencontainers.image.revision"] != revision or
                snapshot["honua"]["source_revision"] != revision or snapshot["honua"]["image_id"] != image["Id"] or
                snapshot["geoserver"]["image_id"] != GEO_IMAGE or snapshot["honua-db"]["image_id"] != bridge.DB_IMAGE):
            errors.append("unexpected application or database identity")
        if errors:
            raise ValueError(errors)
        snapshots[arm] = snapshot
    return snapshots


def edge_oracles(args, proof):
    results = []
    with rasterio.open(args.source) as source:
        for name, col, row in (("interior-block-seam", 254, 254),
                               ("southeast-source-edge", source.width - 256, source.height - 256),
                               ("southeast-partial-coverage", source.width - 128, source.height - 128)):
            window = Window(col, row, 256, 256)
            expected = source.read(1, window=window, boundless=True, masked=True)
            valid = ~np.ma.getmaskarray(expected)
            bbox = ",".join(f"{v:.10f}" for v in source.window_bounds(window))
            arm_rows = []
            for arm in HONUA:
                route = urlsplit(proof["arms"][arm]["route"])
                params = dict(parse_qsl(route.query))
                params["bbox"] = bbox
                request = getattr(args, arm) + route.path + "?" + urlencode(params)
                try:
                    response = urlopen(request, timeout=30)
                except HTTPError as exc:
                    response = exc
                with response:
                    body, status = response.read(), response.status
                result = {"name": name, "arm": arm, "bbox": bbox, "expected_valid": int(valid.sum()),
                          "status": status, "sha256": hashlib.sha256(body).hexdigest(), "matches": False}
                arm_rows.append(result)
                if status != 200 or "json" in response.headers.get("Content-Type", ""):
                    try:
                        result["error_code"] = json.loads(body).get("error", {}).get("code")
                    except (ValueError, AttributeError):
                        result["error_code"] = None
                    continue
                with MemoryFile(body) as file, file.open() as data:
                    out = data.read(1, masked=True)
                    equivalent = (out.shape == expected.shape and data.crs == source.crs and
                                  data.transform.almost_equals(source.window_transform(window), precision=1e-9) and
                                  data.nodata == source.nodata and np.array_equal(~np.ma.getmaskarray(out), valid) and
                                  np.array_equal(out.data[valid], expected.data[valid]))
                    result.update(size=list(out.shape), valid=int(out.count()), matches=equivalent)
            if (name == "southeast-partial-coverage" and
                    all(400 <= r["status"] < 500 for r in arm_rows) and
                    len({(r["status"], r.get("error_code")) for r in arm_rows}) == 1):
                for result in arm_rows:
                    result.update(matches=True, disposition="both servers rejected out-of-domain coordinates")
            results.extend(arm_rows)
    return results


def verify_source(args):
    rows = bridge.pg.sql(args.db, f"""
        SELECT row_to_json(reg) FROM (
            SELECT id, layer_id, description, width, height,
              (SELECT count(*) FROM honua.raster_blocks WHERE raster_data_id=rd.id AND overview_factor=1)
                 AS native_blocks
            FROM honua.raster_data rd WHERE right(description,64)='{args.source_sha256}'
        ) reg
    """).splitlines()
    if len(rows) != 1:
        raise ValueError("expected one checksummed Honua coverage")
    honua = json.loads(rows[0])
    if (honua["width"], honua["height"], honua["native_blocks"]) != (7200, 3600, 435):
        raise ValueError("Honua coverage grid or native blocks changed")
    hashes = subprocess.check_output([
        "docker", "exec", args.geoserver_container, "find", "/opt/geoserver_data", "-type", "f",
        "(", "-iname", "*.tif", "-o", "-iname", "*.tiff", "-o", "-iname", "*.geotiff", ")", "-exec", "sha256sum", "{}", "+"
    ], text=True)
    paths = [line.split(maxsplit=1)[1] for line in hashes.splitlines() if line.startswith(args.source_sha256 + " ")]
    if not paths:
        raise ValueError("GeoServer data directory is missing the checksummed coverage")
    store = importlib.import_module("run-feature-campaign").geoserver_store(
        args.geoserver, os.environ.get("GS_PASS", "geoserver"))
    return {"source_sha256": args.source_sha256, "honua": honua, "geoserver_files": paths,
            "geoserver_postgis_pool": {k: store[k] for k in ("min connections", "max connections", "preparedStatements")}}


def clip_eligibility(db, proof, coverage_id):
    # Count participating coverage blocks, verify the guard and quantify discarded pixels.
    coords = ",".join(str(float(value)) for value in proof["source"]["bbox"].split(","))
    sql = f"""
        WITH selected AS (
            SELECT b.rast, b.band_nodata, ST_Expand(ST_MakeEnvelope({coords},4326), 2*0.05) AS halo,
                   ST_SRID(rd.raster)=4326 AND abs(ST_ScaleX(rd.raster)-0.05) <= 0.05e-9
                        AND abs(ST_ScaleY(rd.raster)+0.05) <= 0.05e-9 AS native_grid
            FROM honua.raster_blocks b JOIN honua.raster_data rd ON b.raster_data_id=rd.id
            WHERE rd.id={int(coverage_id)} AND b.overview_factor=1
              AND b.extent && ST_SetSRID(ST_Expand(ST_MakeEnvelope({coords},4326),0.1),0)
        ), stats AS (
            SELECT *, native_grid AND ST_ScaleX(rast)>0 AND ST_ScaleY(rast)<0
                   AND ST_SkewX(rast)=0 AND ST_SkewY(rast)=0 AND ST_NumBands(rast)=1
                   AND cardinality(band_nodata)=1 AND band_nodata[1] IS NOT NULL
                   AND ST_BandNoDataValue(rast,1)=band_nodata[1]
                   AND ST_BandPixelType(rast,1) IN ('8BUI','8BSI','16BUI','16BSI','32BUI','32BSI') AS eligible,
                   ST_Clip(rast,halo,TRUE) AS clipped
            FROM selected
        )
        SELECT json_build_object('selected',count(*),'eligible',count(*) FILTER (WHERE eligible),
                   'before_pixels',sum(ST_Width(rast)*ST_Height(rast)),
                   'after_pixels',sum(ST_Width(clipped)*ST_Height(clipped))) FROM stats
    """
    return json.loads(bridge.pg.sql(db, sql))


def statement_paths(db):
    # Match normalized SELECTs only. pg_stat_statements may retain a PREPARE prefix.
    statement = """
        SELECT row_to_json(t) FROM (
            SELECT queryid::text, position('ST_Clip(b.rast,window_level.halo,' in query) > 0 AS guarded
            FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
            AND regexp_replace(query, '^PREPARE [a-z0-9_]+([(][^)]*[)])? AS[[:space:]]+', '', 'i')
                LIKE 'WITH frame_source AS (%' AND query LIKE '%ST_AsGDALRaster%'
        ) t
    """
    return {r["queryid"]: r["guarded"] for r in (json.loads(s) for s in bridge.pg.sql(db, statement).splitlines())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arm in (*HONUA, "geoserver"):
        parser.add_argument(f"--{arm}", required=True)
        parser.add_argument(f"--{arm}-container", required=True)
    for arm in HONUA:
        parser.add_argument(f"--{arm}-publish", required=True, type=Path)
    parser.add_argument("--geoserver-db", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--attempts", type=int, default=32)
    args = parser.parse_args()
    if args.attempts < 4 or args.attempts % 4:
        parser.error("attempts must be a positive multiple of 4")
    args.source_sha256 = hashlib.sha256(args.source.read_bytes()).hexdigest()
    if args.source_sha256 != bridge.SOURCE_SHA256:
        raise ValueError("fixture checksum")
    arms = {"baseline": "honua", "candidate": "honua", "geoserver": "geoserver"}
    args.output.mkdir(parents=True, exist_ok=False)
    before = resources(args)
    replay.write_json(args.output / "installations.json", verify_installed_releases(args))
    receipt = verify_source(args)
    replay.write_json(args.output / "source-receipt.json", receipt)
    started = datetime.now(UTC).isoformat()
    proofs = replay.audit(args, arm_servers=arms, products=PRODUCTS)
    replay.write_json(args.output / "oracles.json", proofs)
    if any(p["verdict"] != "Comparable" for p in proofs.values()):
        raise ValueError("source oracle mismatch")
    eligibility = clip_eligibility(args.db, proofs[PRODUCTS[0]]["arms"]["candidate"], receipt["honua"]["id"])
    replay.write_json(args.output / "clipping.json", eligibility)
    if not (eligibility["eligible"] == eligibility["selected"] > 0 and
            eligibility["after_pixels"] < eligibility["before_pixels"]):
        raise ValueError("fixture blocks do not exercise native pre-clipping")
    edges = edge_oracles(args, proofs[PRODUCTS[0]])
    replay.write_json(args.output / "edges.json", edges)
    if not all(e["matches"] for e in edges):
        raise ValueError("edge oracle mismatch")
    blocks = []
    for repeat, order in enumerate(itertools.permutations(arms), start=1):
        for product in (PRODUCTS if repeat % 2 else PRODUCTS[::-1]):
            for arm in order:
                proof = proofs[product]["arms"][arm]
                label = {"repeat": repeat, "clients": 4, "product": product, "arm": arm}
                prior = {}
                rows = replay.block(getattr(args, arm), proof["route"], 4, args.attempts, 2,
                                    first_body_byte=True,
                                    before_measure=(lambda prior=prior: prior.update(bridge.snapshot(args.db))) if arm in HONUA else None)
                replay.validate(rows, proof)
                item = {**label, **replay.block_metrics(rows)}
                first_bytes = [r["first_body_byte_ns"] / 1e6 for r in rows if not r["error"] and
                               r["phase"] == "measure" and r["first_body_byte_ns"] is not None]
                item["first_body_byte_p95_ms"] = replay.percentile(first_bytes)
                item["first_body_bytes_observed"] = len(first_bytes)
                if arm in HONUA:
                    after = bridge.snapshot(args.db)
                    deltas = {key: bridge.pg.delta(prior[key], value) for key, value in after.items()}
                    paths = statement_paths(args.db)
                    ids = {k for k, v in deltas["export"].items() if v["calls"]}
                    item.update(pg_deltas=deltas, database=bridge.database_metrics(deltas, product, args.attempts),
                                guarded_calls=sum(deltas["export"][k]["calls"] for k in ids if paths[k]))
                blocks.append(item)
                replay.append_attempts(args.output / "attempts.csv.gz", label, rows)
                replay.write_json(args.output / "blocks.json", blocks)
                print(repeat, product, arm, item["passed"], item["p95_ms"], item.get("guarded_calls"), flush=True)
    errors = []
    if before != resources(args):
        errors.append("container identity, status or configuration changed")
    cells = [cell for cell in replay.summarize(blocks, proofs, errors, 6, args.attempts,
                                               products=PRODUCTS, arms=("candidate", "baseline", "geoserver"))
             if cell["clients"] == 4]
    for cell in cells:
        product = cell["product"]
        product_blocks = [b for b in blocks if b["product"] == product]
        db_blocks = [b for b in product_blocks if b["arm"] in HONUA]
        cell["db_stages_qualified"] = all(b["database"]["expected_stage_counts"] for b in db_blocks)
        for arm in arms:
            rows = [b for b in product_blocks if b["arm"] == arm]
            if all(b["first_body_bytes_observed"] == args.attempts for b in rows):
                dimensions = proofs[product]["arms"][arm]["dimensions"]
                pixels = dimensions["width"] * dimensions["height"]
                metrics = {
                    "first_body_byte_p95_ms": [b["first_body_byte_p95_ms"] for b in rows],
                    "passed_bytes_s": [b["passed_bytes"] / b["wall_s"] for b in rows],
                    "passed_pixels_s": [pixels * b["passed_s"] for b in rows],
                }
                for key, values in metrics.items():
                    cell["arms"][arm][key] = {"min": min(values), "median": statistics.median(values), "max": max(values)}
            else:
                errors.append(f"{arm} {product} incomplete first-body-byte measurements")
        cell["guarded_calls_per_block"] = {arm: [b["guarded_calls"] for b in db_blocks if b["arm"] == arm]
                                             for arm in HONUA}
        if any(b["guarded_calls"] for b in db_blocks if b["arm"] == "baseline"):
            errors.append("guarded SQL appeared on control")
        if product.startswith("cog-export/") and any(b["guarded_calls"] != args.attempts for b in db_blocks
                                                     if b["arm"] == "candidate"):
            errors.append("guarded SQL missing on native ImageServer export")
        if not cell["qualified"] or not cell["db_stages_qualified"]:
            continue
        for arm in HONUA:
            ratios = [next(b for b in blocks if b["product"] == product and b["arm"] == arm and b["repeat"] == r)["p95_ms"]
                      / next(b for b in blocks if b["product"] == product and b["arm"] == "geoserver" and b["repeat"] == r)["p95_ms"]
                      for r in range(1, 7)]
            cell[f"paired_{arm}_over_geoserver_p95_ms"] = ratios
            cell[f"median_{arm}_over_geoserver_p95_ms"] = statistics.median(ratios)
    replay.write_json(args.output / "summary.json", {
        "design": "uncalibrated shared-host loopback diagnostic, six order permutations, four clients, two warmups per client",
        "started_utc": started, "finished_utc": datetime.now(UTC).isoformat(), "source_sha256": args.source_sha256,
        "repetitions": 6, "attempts_per_block": args.attempts, "clients": 4, "warm_per_client": 2,
        "client_software": {"python": platform.python_version(), "rasterio": rasterio.__version__,
                            "gdal": rasterio.__gdal_version__, "numpy": np.__version__, "machine": platform.machine()},
        "script_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                          (Path(__file__), Path(replay.__file__), Path(bridge.__file__))},
        "resources": before, "errors": errors, "cells": cells,
    })
    return int(bool(errors) or not all(c["qualified"] and c["db_stages_qualified"] for c in cells))


if __name__ == "__main__":
    raise SystemExit(main())
