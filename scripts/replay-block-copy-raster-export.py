"""Four-client loopback diagnostic for native raster windows copied from stored blocks."""

import argparse
import hashlib
import importlib
import itertools
import json
import platform
import statistics
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import rasterio

guarded = importlib.import_module("replay-guarded-raster-export")
bridge = guarded.bridge
replay = guarded.replay
NATIVE = ("cog-export/native256", "wcs/native256")
HONUA = ("baseline", "candidate")
STAGES = ("copy", "export", "selection", "primary_info")
STATEMENTS = """
WITH normalized AS (
    SELECT calls, total_exec_time, shared_blks_hit,
           regexp_replace(query, '^PREPARE [a-z0-9_]+([(][^)]*[)])? AS[[:space:]]+', '', 'i') AS body
    FROM pg_stat_statements
    WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
), staged AS (
    SELECT calls, total_exec_time, shared_blks_hit,
           CASE WHEN body LIKE 'WITH source AS MATERIALIZED (%' AND body LIKE '%ST_AsBinary(b.rast)%' THEN 'copy'
                WHEN body LIKE 'WITH frame_source AS (%' AND body LIKE '%ST_AsGDALRaster%' THEN 'export'
                WHEN body LIKE 'WITH candidate AS (%' AND body LIKE '% AS uniform_nodata,%' THEN 'selection'
                WHEN body LIKE 'SELECT id, layer_id, name, width, height, band_count, pixel_type, srid,%'
                     AND body LIKE '% AS uniform_nodata,%' THEN 'primary_info'
           END AS stage
    FROM normalized
)
SELECT COALESCE(json_object_agg(stage, totals), '{}') FROM (
    SELECT stage, json_build_object('calls', sum(calls), 'exec_ms', sum(total_exec_time),
                                    'shared_hits', sum(shared_blks_hit)) AS totals
    FROM staged WHERE stage IS NOT NULL GROUP BY stage
) stages
"""


def statements(db):
    found = json.loads(bridge.pg.sql(db, STATEMENTS))
    return {stage: found.get(stage, {"calls": 0, "exec_ms": 0, "shared_hits": 0}) for stage in STAGES}


def resources(args):
    snapshots = {}
    for arm in HONUA:
        revision = getattr(args, f"{arm}_revision")
        snapshot = replay.resource_snapshot({
            "honua": getattr(args, f"{arm}_container"), "honua-db": args.db,
            "geoserver": args.geoserver_container, "geoserver-db": args.geoserver_db})
        errors = replay.resource_errors(snapshot)
        image = json.loads(subprocess.check_output(["docker", "image", "inspect", snapshot["honua"]["image_id"]]))[0]
        if (image["Config"]["Labels"]["org.opencontainers.image.revision"] != revision or
                snapshot["honua"]["source_revision"] != revision or
                snapshot["geoserver"]["image_id"] != guarded.GEO_IMAGE or
                snapshot["honua-db"]["image_id"] != bridge.DB_IMAGE):
            errors.append("unexpected application or database identity")
        if errors:
            raise ValueError(errors)
        snapshots[arm] = snapshot
    return snapshots


def stage_errors(block, attempts, served):
    stages = block["stages"]
    copied = block["arm"] == "candidate" and block["product"] in served
    expected = {"copy": attempts if block["arm"] == "candidate" else 0, "export": 0 if copied else attempts}
    return [f"{block['product']} {block['arm']} run {block['repeat']} {stage} calls {stages[stage]['calls']}"
            for stage, calls in expected.items() if stages[stage]["calls"] != calls]


def measure(args, proofs, products):
    blocks = []
    arms = (*HONUA, "geoserver")
    for repeat, order in enumerate(itertools.permutations(arms), start=1):
        for product in (products if repeat % 2 else products[::-1]):
            for arm in order:
                proof = proofs[product]["arms"][arm]
                label = {"repeat": repeat, "clients": 4, "product": product, "arm": arm}
                prior = {}
                rows = replay.block(getattr(args, arm), proof["route"], 4, args.attempts, 2, first_body_byte=True,
                                    before_measure=(lambda prior=prior: prior.update(statements(args.db)))
                                    if arm in HONUA else None)
                replay.validate(rows, proof)
                item = {**label, **replay.block_metrics(rows)}
                if arm in HONUA:
                    after = statements(args.db)
                    item["stages"] = {stage: {key: after[stage][key] - prior[stage][key] for key in after[stage]}
                                      for stage in STAGES}
                blocks.append(item)
                replay.append_attempts(args.output / "attempts.csv.gz", label, rows)
                replay.write_json(args.output / "blocks.json", blocks)
                print(repeat, product, arm, item["passed"], item["p95_ms"], item["passed_s"], flush=True)
    return blocks


def summarize(args, blocks, proofs, products, errors):
    cells = [cell for cell in replay.summarize(blocks, proofs, errors, 6, args.attempts, products=products,
                                               arms=("candidate", "baseline", "geoserver")) if cell["clients"] == 4]
    for cell in cells:
        rows = [b for b in blocks if b["product"] == cell["product"]]
        by_run = {(b["arm"], b["repeat"]): b for b in rows}
        for arm in HONUA:
            arm_rows = [b for b in rows if b["arm"] == arm]
            cell["arms"][arm]["stage_ms_per_request"] = {
                stage: statistics.median(b["stages"][stage]["exec_ms"] / args.attempts for b in arm_rows)
                for stage in STAGES}
            for key in ("p95_ms", "passed_s"):
                ratios = [by_run[arm, r][key] / by_run["geoserver", r][key] for r in range(1, 7)]
                cell[f"paired_{arm}_over_geoserver_{key}"] = ratios
    return cells


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arm in HONUA:
        parser.add_argument(f"--{arm}", required=True, help=f"{arm} Honua origin")
        parser.add_argument(f"--{arm}-container", required=True)
        parser.add_argument(f"--{arm}-publish", required=True, type=Path)
        parser.add_argument(f"--{arm}-revision", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--geoserver", required=True)
    parser.add_argument("--geoserver-container", required=True)
    parser.add_argument("--geoserver-db", required=True)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--attempts", type=int, default=32)
    parser.add_argument("--copied", nargs="+", choices=replay.PRODUCTS, default=list(NATIVE),
                        help="products the candidate must serve from stored blocks without the PostGIS export")
    args = parser.parse_args()
    if args.attempts < 4 or args.attempts % 4:
        parser.error("attempts must be a positive multiple of 4")
    args.source_sha256 = hashlib.sha256(args.source.read_bytes()).hexdigest()
    if args.source_sha256 != bridge.SOURCE_SHA256:
        raise ValueError("fixture checksum")
    args.output.mkdir(parents=True, exist_ok=False)
    before = resources(args)
    replay.write_json(args.output / "installations.json", guarded.verify_installed_releases(args))
    replay.write_json(args.output / "source-receipt.json", guarded.verify_source(args))
    started = datetime.now(UTC).isoformat()
    products = replay.PRODUCTS
    proofs = replay.audit(args, arm_servers={"baseline": "honua", "candidate": "honua", "geoserver": "geoserver"},
                          products=products)
    replay.write_json(args.output / "oracles.json", proofs)
    if any(p["verdict"] != "Comparable" for p in proofs.values()):
        raise ValueError("source oracle mismatch")
    edges = guarded.edge_oracles(args, proofs[NATIVE[0]])
    replay.write_json(args.output / "edges.json", edges)
    if not all(e["matches"] for e in edges) or any(e.get("disposition") for e in edges):
        raise ValueError("edge oracle mismatch")
    blocks = measure(args, proofs, products)
    errors = [e for b in blocks if b["arm"] in HONUA for e in stage_errors(b, args.attempts, args.copied)]
    if before != resources(args):
        errors.append("container identity, status or configuration changed")
    cells = summarize(args, blocks, proofs, products, errors)
    replay.write_json(args.output / "summary.json", {
        "design": "uncalibrated shared-host loopback diagnostic, six order permutations, four clients, two warmups per client",
        "started_utc": started, "finished_utc": datetime.now(UTC).isoformat(), "source_sha256": args.source_sha256,
        "repetitions": 6, "attempts_per_block": args.attempts, "clients": 4, "warm_per_client": 2,
        "client_software": {"python": platform.python_version(), "rasterio": rasterio.__version__,
                            "gdal": rasterio.__gdal_version__, "numpy": np.__version__, "machine": platform.machine()},
        "script_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                          (Path(__file__), Path(guarded.__file__), Path(replay.__file__), Path(bridge.__file__))},
        "resources": before, "revisions": {arm: getattr(args, f"{arm}_revision") for arm in HONUA}, "copied_products": args.copied,
        "errors": errors, "cells": cells,
    })
    return int(bool(errors) or not all(c["qualified"] for c in cells))


if __name__ == "__main__":
    raise SystemExit(main())
