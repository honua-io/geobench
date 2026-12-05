#!/usr/bin/env python3
"""Construct independent ordered-page oracles and summarize the paired HTTP replay."""
import argparse
import csv
import json
import re
import runpy
from itertools import islice
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
PAGES = runpy.run_path(str(HERE.parents[1] / "http-read" / "verify-pages.py"))
CLASSES = {"bbox": 4, "equality": 3, "range": 2, "prefix": 1}


def predicate(workload, url):
    params = parse_qs(urlsplit(url).query)
    if params["limit"] != ["100"] or "offset" in params:
        raise ValueError(f"Unexpected page bounds in {url}")
    if workload == "bbox":
        left, bottom, right, top = map(float, params["bbox"][0].split(","))
        return lambda row: left <= row[3] <= right and bottom <= row[4] <= top
    cql = params["filter"][0]
    if workload == "equality" and (match := re.fullmatch("category='([a-z]+)'", cql)):
        return lambda row: row[1] == match[1]
    if workload == "range" and (match := re.fullmatch(r"temperature >= ([-\d.]+) AND temperature <= ([-\d.]+)", cql)):
        low, high = map(float, match.groups())
        return lambda row: low <= row[2] <= high
    if workload == "prefix" and (match := re.fullmatch(r"feature_name LIKE 'feature\\_([0-9]+)%'", cql)):
        prefix = "feature_" + match[1]
        return lambda row: row[0].startswith(prefix)
    raise ValueError(f"Unrecognized {workload} fixture predicate {cql}")


def oracle(args):
    points = PAGES["fixture"](args.seed, args.layout == "geographic")
    queries = json.loads(args.queries.read_text())
    if len(points) != 100000 or len(queries) != 600:
        raise ValueError("Expected the 100,000-point fixture and 600 workload entries")
    rows = []
    for query in queries:
        matches = predicate(query["workload"], query["url"])
        page = list(islice((key for key, point in points if matches(point)), 101))
        rows.append({**query, "ids": page[:100], "more": len(page) > 100})
    args.output.write_text(json.dumps(rows, separators=(",", ":")) + "\n")


def validate_pages(raw, layout):
    reference = None
    names = {name for name, *_ in PAGES["cases"]()}
    for path in sorted(raw.glob(f"{layout}-*-pages.json")):
        pages = json.loads(path.read_text())
        if pages.keys() != names:
            raise ValueError(f"Incomplete fixture coverage in {path}")
        fingerprint = {k: (v["sha256"], v["etag"], v["matches"]) for k, v in pages.items()}
        if reference is not None and reference != fingerprint:
            raise ValueError(f"Verified pages or entity tags differ at {path}")
        reference = fingerprint


def summarize(args):
    rows = []
    for layout in ("seed", "geographic"):
        validate_pages(args.raw, layout)
        for rep in (1, 2, 3):
            for policy in ("off", "on"):
                label = f"{layout}-{rep}-{policy}"
                if not (args.raw / f"{label}-pages.json").is_file():
                    raise ValueError(f"Missing page oracle for {label}")
                for clients in ("warm", 8, 24):
                    metrics = json.loads((args.raw / f"{label}-{clients}.json").read_text())["metrics"]
                    expected = 200 if clients == "warm" else 600
                    actual = (metrics["iterations"]["count"], metrics["http_reqs"]["count"],
                              metrics["valid_page"]["passes"], metrics["http_req_failed"]["fails"])
                    if actual != (expected,) * 4 or metrics["valid_page"]["fails"] or metrics["http_req_failed"]["passes"]:
                        raise ValueError(f"Incomplete or invalid responses for {label}/{clients}: {actual}")
                    row = {"layout": layout, "round": rep, "policy": policy, "clients": clients, "valid_pages": expected}
                    row["requests_per_s"] = round(metrics["http_reqs"]["rate"], 3)
                    row["p95_ms"] = round(metrics["http_req_duration"]["p(95)"], 3)
                    for name, weight in CLASSES.items():
                        tag = "{workload:" + name + "}"
                        if metrics["http_reqs" + tag]["count"] != expected * weight // 10:
                            raise ValueError(f"Incorrect {name} volume in {label}/{clients}")
                        row[name + "_p95_ms"] = round(metrics["http_req_duration" + tag]["p(95)"], 3)
                    if clients != "warm":
                        rows.append(row)
    with args.output.open("x") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("oracle")
    prepare.add_argument("seed", type=Path)
    prepare.add_argument("queries", type=Path)
    prepare.add_argument("layout", choices=["seed", "geographic"])
    prepare.add_argument("output", type=Path)
    summary = sub.add_parser("summarize")
    summary.add_argument("raw", type=Path)
    summary.add_argument("output", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Fixture verification requires Python assertions enabled")
    if args.command == "oracle":
        oracle(args)
    else:
        summarize(args)


if __name__ == "__main__":
    main()
