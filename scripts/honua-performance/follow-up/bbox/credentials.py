"""Export the source-credential HTTP diagnostic after verifying each measured block."""
import argparse
import hashlib
import json
import re
import statistics
import subprocess
import tarfile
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


def installed_files(container, directory):
    command = ["docker", "cp", f"{container}:{directory}/.", "-"]
    files = {}
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|*") as archive:
            for member in archive:
                entry = {"mode": member.mode, "uid": member.uid, "gid": member.gid}
                if member.isfile():
                    with archive.extractfile(member) as source:
                        entry["sha256"] = hashlib.file_digest(source, "sha256").hexdigest()
                elif member.issym() or member.islnk():
                    entry["link"] = member.linkname
                else:
                    check(member.isdir(), f"Unexpected file type at {member.name}")
                files[str(Path(member.name))] = entry
        check(process.wait() == 0 and files, f"Could not read {directory} from {container}")
    return files


def verify_fixtures(state, output, *, capture=False):
    fixture(state, output, ("honua", "candidate"), CANDIDATE)
    images = exp.read(output / "images.json")
    check(images["honua"]["revision"] == BASE, "Wrong baseline revision")
    # The three layers after the pinned base are WORKDIR, COPY runtime and COPY publish.
    # BuildKit can change their digests when packaging identical files at different times.
    layers = [image["layers"] for image in images.values()]
    check(len(layers[0]) == len(layers[1]) == 11 and layers[0][:-3] == layers[1][:-3],
          "The base image layers differ")
    manifests = {}
    for directory, name in (("/usr/share/dotnet", "runtime-files"), ("/candidate", "publish-files")):
        for arm in ("honua", "candidate"):
            manifest = state / arm / f"{name}.json"
            if capture:
                container = exp.read(state / arm / "handoff.json")["ids"]["honua"]
                persist(manifest, installed_files(container, directory))
            manifests[arm] = exp.read(manifest)
            persist(output / "arms" / arm / manifest.name, manifests[arm])
        before, after = manifests.values()
        if name == "runtime-files":
            check(before == after and "sha256" in before["dotnet"], "The installed .NET runtimes differ")
            continue
        check(before.keys() == after.keys(), "The sets of published files differ")
        changed = [path for path in before if before[path] != after[path]]
        check("Honua.Postgres.dll" in changed and
              all(re.fullmatch(r"Honua\.[A-Za-z.]+\.(dll|pdb)", path)
                  and {k: v for k, v in before[path].items() if k != "sha256"} ==
                      {k: v for k, v in after[path].items() if k != "sha256"}
                  for path in changed), "Unexpected differences in the installed publish")
        for arm, image in images.items():
            check(all(manifests[arm][path]["sha256"] == sha for path, sha in image["file_sha256"].items()),
                  f"Installed publish disagrees with preflight assembly checks for {arm}")


def verify(state, output):
    verify_fixtures(state, output)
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
    parser.add_argument("--verify-fixtures", action="store_true",
                        help="Check running arms and capture the full publish inventories before starting k6")
    args = parser.parse_args()
    if args.state is None:
        print(table(json.loads((args.output / "windows.json").read_text())), end="")
        return
    if args.output.exists():
        parser.error("Use a new output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as staging:
        out = Path(staging) / "evidence"
        if args.verify_fixtures:
            verify_fixtures(args.state.resolve(), out, capture=True)
        else:
            windows = verify(args.state.resolve(), out)
            (out / "table.md").write_text(table(windows))
        out.rename(args.output)


if __name__ == "__main__":
    main()
