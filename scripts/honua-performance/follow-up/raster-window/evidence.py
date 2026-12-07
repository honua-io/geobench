#!/usr/bin/env python3
"""Archive verified WCS experiment artifacts and summarize archived data offline."""
import argparse
import gzip
import json
import statistics
from pathlib import Path

from experiment import SHAPES, VARIANTS, write_json
from replay_http import summarize


def read(path):
    return json.loads(gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes())


def pack(path, data):
    path.write_bytes(gzip.compress(json.dumps(data, sort_keys=True, separators=(",", ":")).encode(), mtime=0))


def archive_timings(args):
    state, out = args.state, args.output
    base = state / args.baseline_capture
    captures = {"baseline": base, "candidate": state / "candidate"}
    out.mkdir(parents=True, exist_ok=True)
    for name in ("fixture", "resources", "metadata-controls", "jit-control"):
        write_json(out / f"{name}.json", read(state / f"{name}.json"))
    controls = read(state / "controls.json")
    assert controls["verified"] and controls["http"]["baseline"] == controls["http"]["candidate"]
    assert len(controls["http"]["baseline"]) == 6
    write_json(out / "controls.json", controls)
    pack(out / "plan-samples.json.gz", read(base / "plans.json"))
    pack(out / "plans.json.gz", {p.stem: read(p) for p in sorted(base.glob("plan-*.json"))})
    pack(out / "query-inputs.json.gz", {arm: {s: read(d / f"{s}.json") for s in SHAPES}
                                       for arm, d in captures.items()})
    pack(out / "http-blocks.json.gz", [read(p) for p in sorted((state / "paired").glob("pair*.json"))])
    diagnostic = state / "first-pair-diagnostic"
    if diagnostic.exists():
        blocks = [read(diagnostic / f"pair1-{arm}.json") for arm in ("baseline", "candidate")]
        assert all(b["summary"] == summarize(b["rows"]) and b["summary"]["errors"] == 0 for b in blocks)
        assert not blocks[1]["export_sql_window"]
        pack(out / "initial-http-only-diagnostic.json.gz", {
            "reason": "The SQL selector missed the candidate's PREPARE representative. "
                      "These two blocks are excluded from the verified paired series.",
            "blocks": blocks,
        })
    write_json(out / "oracles.json", {arm: read(d / "oracle.json") for arm, d in captures.items()})
    pack(out / "sql-signatures.json.gz", {s: read(base / f"signatures-{s}.json") for s in SHAPES})
    summary(out)


def stats(values):
    return {"median": statistics.median(values), "min": min(values), "max": max(values)}


def compare(ordered):
    base, changed = [list(values) for values in zip(*ordered, strict=True)]
    return {"baseline": stats(base), "candidate": stats(changed),
            "paired_percent_change": stats([100 * (c / b - 1) for b, c in ordered]) if all(base) else None}


def summary(folder):
    blocks = read(folder / "http-blocks.json.gz")
    plans = read(folder / "plan-samples.json.gz")
    oracles = read(folder / "oracles.json")
    rows = {pair: [] for pair in sorted({b["pair"] for b in blocks})}
    for pair in rows:
        rows[pair] = [next(b for b in blocks if b["pair"] == pair and b["arm"] == a) for a in ("baseline", "candidate")]
    assert len(blocks) == 6 and len(rows) == 3 and len(plans) == 96
    assert oracles["candidate"] == oracles["baseline"]
    hashes = {r["shape"]: r["tiff_sha256"] for r in oracles["baseline"]}
    for b in blocks:
        assert b["summary"] == summarize(b["rows"]) and b["summary"]["errors"] == 0 and b["warmup"]["errors"] == 0
        assert all(row["status"] == 200 and row["mime"] == "image/tiff" and row["sha256"] == hashes[row["shape"]] for row in b["rows"])
        assert b["summary"]["n"] == sum(v["calls"] for v in b["export_sql_window"].values()) == 80
        assert sum(v["calls"] for v in b["primary_info_sql_window"].values()) == 80
        assert b["clients"] == 2 and b["warmup"]["n"] == 10 and len(b["shapes"]) == 5
        for shape in b["shapes"]:
            sample = [row for row in b["rows"] if row["shape"] == shape]
            assert len(sample) == 16 and summarize(sample) == b["by_shape"][shape]
    def metric(fn):
        return compare([[fn(b) for b in pair] for pair in rows.values()])

    def statement(b, fields, key="export_sql_window"):
        return sum(sum(v[k] for k in fields) for v in b[key].values()) / b["summary"]["n"]

    def relation(b, name, prefix):
        return sum(v for k, v in b["raster_table_window"].get(name, {}).items()
                   if k.startswith(prefix)) / b["summary"]["n"]

    result = {"requests": sum(b["summary"]["n"] for b in blocks), "warmups": sum(b["warmup"]["n"] for b in blocks),
              "p95_ms": metric(lambda b: b["summary"]["p95_nearest_rank_ms"]),
              "rps": metric(lambda b: b["rps"]), "per_shape_p95_ms": {},
              "sql_per_http": {}, "primary_info_sql_per_http": {}, "raster_accesses_per_http": {}, "explain": {}}
    for shape in blocks[0]["shapes"]:
        result["per_shape_p95_ms"][shape] = metric(lambda b, shape=shape: b["by_shape"][shape]["p95_nearest_rank_ms"])
    for label, fields in {"calls": ["calls"], "execution_ms": ["total_exec_time"], "planning_ms": ["total_plan_time"],
                          "shared_accesses": ["shared_blks_hit", "shared_blks_read"]}.items():
        result["sql_per_http"][label] = metric(lambda b, fields=fields: statement(b, fields))
        result["primary_info_sql_per_http"][label] = metric(lambda b, fields=fields: statement(b, fields, "primary_info_sql_window"))
    result["sql_per_http"]["temp_read_and_write_blocks_by_arm_pair"] = [
        [statement(b, ["temp_blks_read", "temp_blks_written"]) for b in pair] for pair in rows.values()]
    for table in ("raster_data", "raster_blocks"):
        for prefix in ("", "toast_"):
            result["raster_accesses_per_http"][f"{table}_{prefix}read_and_hits"] = metric(lambda b, table=table, prefix=prefix: relation(b, table, prefix))
    for shape in SHAPES:
        result["explain"][shape] = {}
        for variant in VARIANTS:
            tests = [r for r in plans if r["shape"] == shape and r["variant"] == variant and not r["warmup"]]
            assert len(tests) == 3
            result["explain"][shape][variant] = {key: stats([r[key] for r in tests]) for key in (
                "execution_ms", "plan_ms", "native_blocks_readers", "native_blocks_loops", "native_blocks_rows",
                "frame_loops", "canvas_clip_loops", "jit_functions", "shared_hit_blocks", "shared_read_blocks",
                "temp_read_blocks", "temp_written_blocks")}
    write_json(folder / "summary.json", result)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="mode", required=True)
    arch = sub.add_parser("archive")
    arch.add_argument("--state", type=Path, required=True)
    arch.add_argument("--baseline-capture", default="base")
    for parser in (arch, sub.add_parser("summarize")):
        parser.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.mode == "archive":
        archive_timings(args)
    else:
        summary(args.output)


if __name__ == "__main__":
    main()
