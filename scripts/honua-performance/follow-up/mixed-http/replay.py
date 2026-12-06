"""Probe response equivalence, replay concurrent mixed HTTP reads, and summarize paired runs."""

import argparse
import collections
import concurrent.futures
import datetime
import http.client
import json
import math
import random
import statistics
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from oracles import canonical, digest, inspect, require, wire_digest
from workload import build


def load(path):
    return json.loads(Path(path).read_text())


def save(path, data):
    Path(path).write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")


def now():
    return datetime.datetime.now(datetime.UTC).isoformat()


def connect(base):
    uri = urlsplit(base)
    require(uri.scheme in ("http", "https") and uri.hostname and uri.path in ("", "/") and not uri.query,
            "--base must be an HTTP(S) origin")
    cls = http.client.HTTPConnection if uri.scheme == "http" else http.client.HTTPSConnection
    return cls(uri.hostname, uri.port, timeout=60)


def request(conn, case, etag):
    headers = {"Host": "localhost", "Accept-Encoding": "identity"}
    if case.kind == "conditional":
        headers["If-None-Match"] = etag
    conn.request("GET", case.path, headers=headers)
    resp = conn.getresponse()
    return resp.status, (resp.getheader("Content-Type") or "").split(";")[0].lower(), resp.getheader("ETag"), resp.read()


def probe(args):
    fixture = load(args.fixture)
    cases, ref = build(fixture)
    conn = connect(args.base)
    out = {"endpoint": args.base, "utc": now(), "fixture_sha256": digest(canonical(fixture)), "cases": {}}
    etag = None
    errors = []
    try:
        for case in [*cases, ref]:
            try:
                status, mime, tag, body = request(conn, case, etag)
                require(status == (304 if case.kind == "conditional" else 200), f"HTTP {status}: {body[:160]!r}")
                mime_suffix = {"geojson": "json", "json": "json", "png": "png", "pbf": "protobuf", "xml": "xml"}
                if case.kind in mime_suffix:
                    require(mime_suffix[case.kind] in mime or (case.kind == "pbf" and mime == "application/octet-stream"),
                            f"unexpected content type {mime}: {body[:160]!r}")
                if case.name == "native_item":
                    require(tag, "missing native item ETag")
                    etag = tag
                if case.kind == "conditional":
                    require(tag == etag, "304 ETag differs from validator")
                sem, shape = inspect(case, body, fixture)
                out["cases"][case.name] = {"path": case.path, "status": status, "mime": mime,
                                           "wire_sha256": wire_digest(case, body), "semantic_sha256": sem,
                                           "shape": shape, "bytes": len(body)}
            except (ValueError, KeyError, TypeError, IndexError, OSError, http.client.HTTPException, SyntaxError) as exc:
                errors.append(f"{case.name}: {type(exc).__name__}: {exc}")
                conn.close()
    finally:
        conn.close()
    out["etag"] = etag
    if not errors:
        oracle = out["cases"]
        nearest = oracle["wms_nearest"]["shape"]["pixels_sha256"]
        if nearest != oracle[ref.name]["shape"]["pixels_sha256"] or nearest == oracle["control_wms_default"]["shape"]["pixels_sha256"]:
            errors.append("TIME request did not match the nearest map or was indistinguishable from the default-time map")
    out["errors"] = errors
    save(args.output, out)
    if errors:
        raise SystemExit("\n".join(errors))


def equivalence(first, second):
    require(not first["errors"] and not second["errors"], "probe contains errors")
    require(first["fixture_sha256"] == second["fixture_sha256"], "fixture differs between probes")
    require(first["etag"] == second["etag"], "native item ETag changed between revisions")
    a, b = first["cases"], second["cases"]
    require(a.keys() == b.keys(), "probe case sets differ")
    for key in a:
        for attr in ("path", "status", "mime", "semantic_sha256", "shape"):
            require(a[key][attr] == b[key][attr], f"{key}: unequal {attr}")
    return len(a)


def schedule(cases, cycles, seed):
    rnd = random.Random(seed)
    output = []
    for _ in range(cycles):
        output.extend(rnd.sample(cases, len(cases)))
    return output


def run(args):
    f, ref = load(args.fixture), load(args.oracle)
    require(not ref["errors"] and ref["fixture_sha256"] == digest(canonical(f)), "fixture or probe failed")
    require(args.clients > 0 and args.cycles > 0 and args.warmup > 0 and args.pair >= 1, "positive counts required")
    cases, _ = build(f)
    for case in cases:
        require(ref["cases"][case.name]["path"] == case.path, f"probe URL differs for {case.name}")

    def send(conn, case):
        row = {"case": case.name}
        start = time.perf_counter_ns()
        end = None
        try:
            status, mime, tag, body = request(conn, case, ref["etag"])
            end = time.perf_counter_ns()
            expected = ref["cases"][case.name]
            row.update(status=status, bytes=len(body))
            if status != expected["status"] or mime != expected["mime"]:
                row["mime"] = mime
                if "xml" in mime or "json" in mime or mime.startswith("text/"):
                    row["error_body"] = body[:512].decode("utf-8", errors="replace")
                raise ValueError(f"unexpected HTTP {status} {mime}")
            require(wire_digest(case, body) == expected["wire_sha256"], "response fingerprint changed")
            if case.name in ("native_item", "native_conditional"):
                require(tag == ref["etag"], "native item ETag changed")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if end is None:
                end = time.perf_counter_ns()
            row["error"] = f"{type(exc).__name__}: {exc}"
            conn.close()
        row["latency_us"] = round((end - start) / 1000)
        return row, end

    conns = [connect(args.base) for _ in range(args.clients)]

    def warmup(worker):
        failures = []
        for index, case in enumerate(schedule(cases, args.warmup, 1000 + worker)):
            result, _ = send(conns[worker], case)
            if "error" in result:
                failures.append({"client": worker, "index": index, **result})
        return failures

    requests = schedule(cases, args.cycles, args.pair)
    require(len(requests) >= args.clients, "too few requests to keep every client busy")
    barrier = threading.Barrier(args.clients + 1)

    def measure(worker):
        rows = []
        barrier.wait()
        for i in range(worker, len(requests), args.clients):
            row, end = send(conns[worker], requests[i])
            rows.append({"sequence": i, **row})
        return rows, end

    try:
        with concurrent.futures.ThreadPoolExecutor(args.clients) as pool:
            warmup_failures = [row for part in pool.map(warmup, range(args.clients)) for row in part]
            jobs = [pool.submit(measure, worker) for worker in range(args.clients)]
            utc = now()
            start_ns = time.perf_counter_ns()
            barrier.wait()
            blocks = [job.result() for job in jobs]
    finally:
        for conn in conns:
            conn.close()
    elapsed = (max(end for _, end in blocks) - start_ns) / 1e9
    out = {"arm": args.arm, "pair": args.pair, "utc_start": utc, "clients": args.clients,
           "cycles": args.cycles, "warmup_cycles_per_client": args.warmup, "elapsed_s": elapsed,
           "warmup_failures": warmup_failures,
           "fixture_sha256": ref["fixture_sha256"], "oracle_sha256": digest(canonical(ref)),
           "schedule_sha256": digest(canonical([case.name for case in requests])),
           "eligible_cases": [case.name for case in cases if case.eligible],
           "samples": sorted((s for rows, _ in blocks for s in rows), key=lambda s: s["sequence"])}
    save(args.output, out)
    errors = sum("error" in sample for sample in out["samples"])
    if errors or warmup_failures:
        print(f"{len(warmup_failures)} failed warmup and {errors} failed measured requests in {args.output}", file=sys.stderr)
        raise SystemExit(3)


def p95(samples):
    return sorted(samples)[math.ceil(len(samples) * .95) - 1]


def block_metrics(samples, elapsed):
    success = [s for s in samples if "error" not in s]
    return {"attempts": len(samples), "errors": len(samples) - len(success), "attempts_per_s": len(samples) / elapsed,
            "ok_per_s": len(success) / elapsed,
            "p95_ms": p95([s["latency_us"] for s in samples]) / 1000,
            "ok_p95_ms": p95([s["latency_us"] for s in success]) / 1000 if success else None}


def range_stats(values):
    numbers = [v for v in values if v is not None]
    return {"median": statistics.median(numbers), "min": min(numbers), "max": max(numbers)} if numbers else None


def summarize(args):
    probes = {arm: load(getattr(args, arm + "_oracle")) for arm in ("baseline", "candidate")}
    equal = equivalence(*probes.values())
    pairs = collections.defaultdict(dict)
    for file in args.runs:
        row = load(file)
        pair, arm = row["pair"], row["arm"]
        require(row["oracle_sha256"] == digest(canonical(probes[arm])), f"wrong oracle for {file}")
        require(arm not in pairs[pair], f"duplicate {pair} {arm}")
        pairs[pair][arm] = row
    runs, changes = [], collections.defaultdict(lambda: collections.defaultdict(list))
    for pair, arms in sorted(pairs.items()):
        require(set(arms) == set(probes), f"unpaired block {pair}")
        a, b = arms["baseline"], arms["candidate"]
        for key in ("clients", "cycles", "warmup_cycles_per_client", "schedule_sha256", "eligible_cases", "fixture_sha256"):
            require(a[key] == b[key], f"pair {pair}: unequal {key}")
        endpoints = {}
        for arm, row in arms.items():
            samples = row["samples"]
            groups = collections.defaultdict(list)
            for sample in samples:
                groups[sample["case"]].append(sample)
            require(set(groups) == set(probes[arm]["cases"]) - {"reference_wms_exact"}, "incomplete workload")
            require(all(len(g) == row["cycles"] for g in groups.values()), "unbalanced workload")
            groups["overall"] = samples
            endpoints[arm] = {case: block_metrics(values, row["elapsed_s"]) for case, values in groups.items()}
            eligible = [s for s in samples if s["case"] in row["eligible_cases"]]
            eligible_successes = sum("error" not in s for s in eligible)
            runs.append({"pair": pair, "arm": arm, "utc_start": row["utc_start"], "elapsed_s": row["elapsed_s"],
                         "clients": row["clients"], "cycles": row["cycles"], "eligible": len(eligible),
                         "eligible_successes": eligible_successes, "eligible_errors": len(eligible) - eligible_successes,
                         "eligible_share": len(eligible) / len(samples), "warmup_errors": len(row.get("warmup_failures", [])),
                         "metrics": endpoints[arm]})
        for case, baseline in endpoints["baseline"].items():
            for metric in ("p95_ms", "ok_p95_ms", "attempts_per_s", "ok_per_s"):
                first = baseline[metric]
                candidate = endpoints["candidate"][case][metric]
                if first and candidate is not None:
                    changes[case][metric].append(100 * (candidate / first - 1))
    result = {"equivalent_case_count_including_reference": equal, "runs": runs, "variability": {},
              "paired_candidate_change_pct": {case: {m: range_stats(v) for m, v in metrics.items()}
                                              for case, metrics in sorted(changes.items())}}
    for arm in probes:
        subset = [run for run in runs if run["arm"] == arm]
        result["variability"][arm] = {
            case: {m: range_stats([row["metrics"][case][m] for row in subset]) for m in ("p95_ms", "ok_p95_ms", "attempts_per_s", "ok_per_s")}
            for case in sorted(subset[0]["metrics"])}
    save(args.output, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for verb in ("probe", "run", "check", "summarize"):
        sub = subs.add_parser(verb)
        if verb in ("probe", "run"):
            sub.add_argument("--base", required=True)
            sub.add_argument("--fixture", type=Path, default=Path(__file__).with_name("fixture.json"))
        if verb in ("probe", "run", "summarize"):
            sub.add_argument("--output", type=Path, required=True)
        if verb == "run":
            sub.add_argument("--arm", required=True, choices=("baseline", "candidate"))
            sub.add_argument("--oracle", required=True)
            sub.add_argument("--pair", type=int, required=True)
            sub.add_argument("--clients", type=int, default=4)
            sub.add_argument("--cycles", type=int, default=60)
            sub.add_argument("--warmup", type=int, default=2)
        if verb in ("check", "summarize"):
            sub.add_argument("--baseline-oracle", required=True)
            sub.add_argument("--candidate-oracle", required=True)
        if verb == "summarize":
            sub.add_argument("--runs", required=True, nargs="+")
    args = parser.parse_args()
    if args.command == "check":
        count = equivalence(load(args.baseline_oracle), load(args.candidate_oracle))
        print(f"{count} equivalent HTTP responses including exact-time WMS reference")
    else:
        {"probe": probe, "run": run, "summarize": summarize}[args.command](args)


if __name__ == "__main__":
    main()
