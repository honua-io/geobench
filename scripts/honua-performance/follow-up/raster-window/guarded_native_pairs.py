#!/usr/bin/env python3
"""Qualify and time guarded block clipping with Honua's empty-frame fix."""

import argparse
import gzip
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

import guarded_preclip as clip
from experiment import WCS_PARAMETER_TYPES, sql, write_json

CASES = ("native256", "hd512", "small", "large")
CAPTURED_PRODUCTS = {"native256": "wcs/native256", "hd512": "cog-export/hd512"}
EMPTY_CASES = {"fully_outside", "outside_within_halo", "outside_at_halo"}
BLOCK_COUNTERS = (
    "Shared Hit Blocks",
    "Shared Read Blocks",
    "Temp Read Blocks",
    "Temp Written Blocks",
)
PAIRS = 12


def parse_rows(raw):
    parts = re.split(r"^@@(.+)$", raw, flags=re.MULTILINE)
    return {
        key: json.loads(value)
        for key, value in zip(parts[1::2], parts[2::2], strict=True)
    }


def verify_products(capture, requests, rows):
    for name in requests:
        baseline, candidate = (
            rows[f"{name}:{arm}"] for arm in ("baseline", "candidate")
        )
        if baseline != candidate:
            raise ValueError(f"{name}: output differs")
        if name in EMPTY_CASES:
            if baseline is not None:
                raise ValueError(
                    f"{name}: expected zero SQL rows ahead of the NoData canvas"
                )
        elif (
            not baseline
            or not baseline.get("sha256")
            or not baseline.get("bands")
            or baseline["bytes"] <= 0
        ):
            raise ValueError(f"{name}: expected a valid raster")
        if (
            name in CAPTURED_PRODUCTS.values()
            and baseline["sha256"] != capture[name]["http_sha256"]
        ):
            raise ValueError(f"{name}: differs from public TIFF")


def measured_statements(capture, forms):
    params = clip.prior["cases"](capture)
    statements = [
        "BEGIN;",
        "SET LOCAL statement_timeout='20s';",
        "SET LOCAL plan_cache_mode='force_custom_plan';",
    ]

    def collect(tag, statement):
        statements.extend([r"\echo @@" + tag, statement + ";"])

    collect(
        "env",
        """SELECT json_build_object('postgres',version(),'postgis',postgis_full_version(),
        'jit',current_setting('jit'),'registration',(SELECT description FROM honua.raster_data WHERE id=4),
        'blocks',(SELECT count(*) FROM honua.raster_blocks WHERE raster_data_id=4 AND overview_factor=1))""",
    )
    for arm, query in forms.items():
        for prefix, statement in (
            ("run", query),
            ("sig", clip.prior["signature"](query)),
        ):
            statements.append(
                f"PREPARE {prefix}_{arm}({WCS_PARAMETER_TYPES}) AS {statement};"
            )
    for case in CASES:
        args = ", ".join(params[case])
        for arm in forms:
            collect(f"sig/{case}/{arm}", f"EXECUTE sig_{arm}({args})")

    for run in range(-2, PAIRS):
        for position in range(len(CASES)):
            case_index = (position + run) % len(CASES)
            case = CASES[case_index]
            args = ", ".join(params[case])
            arms = forms if (run + case_index) % 2 == 0 else reversed(forms)
            for arm in arms:
                collect(
                    f"plan/{case}/{run}/{arm}",
                    f"EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) EXECUTE run_{arm}({args})",
                )
    statements.append("ROLLBACK;")
    return "\n".join(statements)


def measured_report(capture, archive, forms, rows, started):
    env = rows["env"]
    if env["blocks"] != 435 or not env["registration"].endswith(
        capture["wcs/native256"]["source_sha256"]
    ):
        raise ValueError(
            "Expected the registered campaign raster with 435 native blocks"
        )
    report = {
        "started": started,
        "ended": datetime.now(UTC).isoformat(),
        "env": env,
        "public_queries_gzip_sha256": hashlib.sha256(archive).hexdigest(),
        "queries_sha256": {
            k: hashlib.sha256(q.encode()).hexdigest() for k, q in forms.items()
        },
        "oracles": {},
        "measured": {},
        "summary": {},
    }
    for case in CASES:
        signature = rows[f"sig/{case}/baseline"]
        if (
            signature != rows[f"sig/{case}/guarded"]
            or not signature
            or not signature.get("sha256")
            or not signature.get("bands")
            or signature["bytes"] <= 0
        ):
            raise ValueError(f"{case}: timed products differ or are empty")
        if (
            case in CAPTURED_PRODUCTS
            and signature["sha256"] != capture[CAPTURED_PRODUCTS[case]]["http_sha256"]
        ):
            raise ValueError(f"{case}: differs from captured HTTP bytes")
        report["oracles"][case] = signature
        measurements = report["measured"][case] = {}
        for arm in forms:
            samples = measurements[arm] = []
            for run in range(PAIRS):
                plan = rows[f"plan/{case}/{run}/{arm}"][0]
                samples.append(
                    {
                        "wall_ms": plan["Execution Time"],
                        "planning_ms": plan["Planning Time"],
                        **{k: plan["Plan"][k] for k in BLOCK_COUNTERS},
                    }
                )
        ratios = [
            a["wall_ms"] / b["wall_ms"]
            for a, b in zip(
                measurements["guarded"], measurements["baseline"], strict=True
            )
        ]
        report["summary"][case] = {
            **{
                arm: median(s["wall_ms"] for s in samples)
                for arm, samples in measurements.items()
            },
            "paired_median_change_pct": 100 * (median(ratios) - 1),
            "pairs_faster": sum(r < 1 for r in ratios),
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", required=True, help="Dedicated PostGIS fixture container"
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    archive = clip.prior["PREVIOUS"].read_bytes()
    capture = json.loads(gzip.decompress(archive))
    for entry in capture.values():
        entry["query"] = clip.prior["once"](
            entry["query"],
            "WHERE frame_source.rast IS NOT NULL",
            "WHERE NOT ST_IsEmpty(frame_source.rast)",
        )
    requests = clip.cases(capture)
    rows = parse_rows(sql(args.db, clip.statements(capture, requests)))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_json(args.output_dir / "oracles.json", rows)
    verify_products(capture, requests, rows)

    baseline = capture["wcs/native256"]["query"]
    forms = {"baseline": baseline, "guarded": clip.query_variant(baseline)}
    started = datetime.now(UTC).isoformat()
    measured = parse_rows(sql(args.db, measured_statements(capture, forms)))
    report = measured_report(capture, archive, forms, measured, started)
    write_json(args.output_dir / "paired.json", report)
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
