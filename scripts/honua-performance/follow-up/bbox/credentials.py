"""Export the source-credential HTTP diagnostic after verifying each measured block."""
import argparse
import json
import re
import statistics
import tempfile
from pathlib import Path

import experiment as exp
from export import check, fixture, persist, verify_block

BASE = "99531f8e44a309934fee865534e728f8b60ea769"
CANDIDATE = "3a8f725a7c767f39dca13f882325ae469244764f"
SHAPES = ("bbox-small", "bbox-medium")
CLIENTS = (1, 10)
PAIRS = 3
WARM_SECONDS = 15
SECONDS = 20


def verify(state, output):
    fixture(state, output, ("honua", "candidate"), CANDIDATE)
    images = exp.read(output / "images.json")
    check(images["honua"]["revision"] == BASE, "Wrong baseline revision")
    # image.sh copies the pinned base, work directory, runtime and finally the publish.
    check(images["honua"]["layers"][:-1] == images["candidate"]["layers"][:-1],
          "Runtime or base image layers differ")
    windows = []
    last_end = ""
    for clients in CLIENTS:
        for shape in SHAPES:
            for pair in range(1, PAIRS + 1):
                roles = ("honua", "candidate") if pair % 2 else ("candidate", "honua")
                for arm in roles:
                    tag = f"{shape}-{clients}vu-{pair}-{arm}"
                    path = state / "blocks" / tag
                    target = output / "blocks" / tag
                    verify_block(path, arm, shape, exp.read(state / arm / "oracle.json"), target,
                                 clients=clients, seconds=SECONDS, warm_seconds=WARM_SECONDS)
                    receipt = exp.read(target / "summary.json")
                    check(last_end < receipt["measurement_start_utc"] < receipt["measurement_end_utc"],
                          f"Block order disagrees with timestamps at {tag}")
                    last_end = receipt["measurement_end_utc"]
                    log = path / "kms-decrypt.log"
                    calls = log.read_text().splitlines()
                    check(calls and all(re.search(r"AWS kms\.Decrypt => 200\s*$", line) for line in calls)
                          and receipt["kms"] == {"log_sha256": exp.sha256(log), "decrypt_calls": len(calls)},
                          f"Failed or unverified LocalStack calls at {tag}")
                    http = receipt["measurement"]
                    pages = receipt["sql_window_http_requests"]
                    windows.append({"tag": tag, "pair": pair, "clients": clients, "shape": shape, "arm": arm,
                                    "rps": http["throughput"], "p95_ms": http["http_req_duration_ms"]["p95"],
                                    "kms_decrypt_calls": len(calls), "completed_pages_including_preflight": pages,
                                    "kms_decrypt_calls_per_page": len(calls) / pages})
    check({r["tag"] for r in windows} == {p.name for p in (state / "blocks").iterdir()},
          "Observed block set differs from the scheduled matrix")
    persist(output / "windows.json", windows)
    return windows


def table(windows):
    def treatment(values):
        return f"{statistics.median(values):.2f} ({min(values):.2f}–{max(values):.2f})"

    rows = [("| OGC page | VUs | Metric | Parent median (range) | Candidate median (range) | "
             "Paired median change (range) |"),
            "| --- | ---: | --- | ---: | ---: | ---: |"]
    for clients in CLIENTS:
        for shape in SHAPES:
            for field, label in (("rps", "requests/s"), ("p95_ms", "p95 ms"),
                                 ("kms_decrypt_calls_per_page", "KMS decrypts/page")):
                arms = [[r[field] for r in windows if r["clients"] == clients and
                         r["shape"] == shape and r["arm"] == arm] for arm in ("honua", "candidate")]
                changes = [(after / before - 1) * 100 for before, after in zip(*arms, strict=True)]
                rows.append(f"| {shape} | {clients} | {label} | {treatment(arms[0])} | "
                            f"{treatment(arms[1])} | {treatment(changes)}% |")
    return "\n".join(rows) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.state is None:
        print(table(json.loads((args.output / "windows.json").read_text())), end="")
        return
    if args.output.exists():
        parser.error("Use a new output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as staging:
        out = Path(staging) / "evidence"
        windows = verify(args.state.resolve(), out)
        (out / "table.md").write_text(table(windows))
        out.rename(args.output)


if __name__ == "__main__":
    main()
