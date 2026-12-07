"""Record and independently verify alternating equality requests on two instrumented releases."""
import argparse
import fcntl
import gzip
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "bbox"))
from analyze import summarize
from experiment import read, runner

# Requests per client. Each image gets an independent warmup and three alternating windows.
CLIENTS = {1: (75, 150), 10: (15, 40)}
ROUNDS = 3


def persist(path, payload):
    path.write_text(json.dumps(payload, indent=2) + "\n")


def equality_oracle(state):
    oracles = []
    for arm in ("honua", "candidate"):
        oracle = read(state / arm / "oracle.json")
        req, = [item for item in oracle["requests"] if item["id"] == "equality"]
        oracles.append({key: oracle[key] for key in ("crs", "fields")} | {"requests": [req]})
    if oracles[0] != oracles[1]:
        raise ValueError("Independent source oracles disagree")
    expected = oracles[0]["requests"][0]["expected"]
    if expected["matched"] != 9977 or len(expected["features"]) != 100:
        raise ValueError("Expected the complete ordered equality page and exact match count")
    return oracles[0]


def record(state, output, kms):
    output.mkdir(parents=True, exist_ok=False)
    oracle = output / "oracle.json.gz"
    oracle.write_bytes(gzip.compress(json.dumps(equality_oracle(state)).encode(), mtime=0))
    origins = [read(state / arm / "handoff.json")["base"] for arm in ("honua", "candidate")]
    with open(runner.HOST_MEASUREMENT_LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for clients, (warm, measured) in CLIENTS.items():
            dest = output / "raw" / str(clients)
            env = {**os.environ, "GEOBENCH_STAGE_CLIENTS": str(clients), "GEOBENCH_STAGE_WARM_PER_CLIENT": str(warm),
                   "GEOBENCH_STAGE_SHAPES": "equality"}
            subprocess.run(["node", str(HERE.parent / "replay.mjs"), origins[0], str(oracle), str(dest),
                            "credential-pair", str(ROUNDS), str(measured), origins[1]], check=True, env=env)
            for file in sorted(dest.glob("*.json.gz")):
                with gzip.open(file, "rt") as stream:
                    block = json.load(stream)
                log = subprocess.check_output(["docker", "logs", "--timestamps", "--since", block["startUtc"],
                                              "--until", block["endUtc"], kms], text=True, stderr=subprocess.STDOUT)
                # The emulator also serves the two idle application background workers.
                lines = [line for line in log.splitlines() if "AWS kms.Decrypt => " in line]
                if not lines or any(not re.search(r"AWS kms\.Decrypt => 200\s*$", line) for line in lines):
                    raise ValueError(f"Missing or failed KMS decrypts for {file}")
                file.with_suffix("").with_suffix(".kms.gz").write_bytes(
                    gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0))


def verify(output):
    oracle = json.loads(gzip.decompress((output / "oracle.json.gz").read_bytes()))
    request, = oracle["requests"]
    expected = request["expected"]
    if request["id"] != "equality" or expected["matched"] != 9977 or len(expected["features"]) != 100:
        raise ValueError("Invalid equality oracle")
    summaries = []
    used = set()
    last_end = ""
    for clients, (warm, measured) in CLIENTS.items():
        for round_number in range(ROUNDS + 1):
            roles = ("candidate", "parent") if round_number and round_number % 2 == 0 else ("parent", "candidate")
            for arm in roles:
                file = output / "raw" / str(clients) / f"{arm}-{round_number}-equality.json.gz"
                kms_file = file.with_suffix("").with_suffix(".kms.gz")
                with gzip.open(file, "rt") as stream:
                    block = json.load(stream)
                observed = gzip.decompress(kms_file.read_bytes()).decode().splitlines()
                if not observed or any(not re.search(r"AWS kms\.Decrypt => 200\s*$", line) for line in observed):
                    raise ValueError("Invalid KMS log")
                start = datetime.fromisoformat(block["startUtc"])
                end = datetime.fromisoformat(block["endUtc"])
                timestamps = [datetime.fromisoformat(line.split(maxsplit=1)[0]) for line in observed]
                if any(stamp < start or stamp > end for stamp in timestamps):
                    raise ValueError(f"KMS log contains calls outside {file}")
                if (block["mode"], block["round"], block["shape"], block["clients"], block["perClient"]) != (
                        arm, round_number, "equality", clients, warm if round_number == 0 else measured):
                    raise ValueError(f"Unexpected block identity at {file}")
                ids = {row["id"] for row in block["samples"]}
                count = len(block["samples"])
                pairs = {(row["client"], row["seq"]) for row in block["samples"]}
                if pairs != {(client, seq) for client in range(clients) for seq in range(block["perClient"])}:
                    raise ValueError("Unexpected client sequence")
                if len(ids) != count or used & ids or not last_end <= block["startUtc"] < block["endUtc"]:
                    raise ValueError("Overlapping blocks or trace IDs")
                used.update(ids)
                last_end = block["endUtc"]
                summary = summarize(block)
                summary.update(observed_kms_decrypts=len(observed), matched=expected["matched"],
                               returned=len(expected["features"]))
                # Docker timestamp selection has millisecond resolution at the HTTP boundaries.
                # Include background traffic in the raw count and tolerate a single boundary call.
                if len(observed) + 1 < summary["provider_calls"]:
                    raise ValueError(f"Insufficient KMS observations for {file}: {len(observed)} vs {summary['provider_calls']}")
                if summary["provider_calls"] < math.ceil(count / clients):
                    raise ValueError("Provider demand below possible in-flight sharing")
                summaries.append(summary)
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="Private pre-provisioned credential experiment directory")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--kms-container")
    args = parser.parse_args()
    if args.state:
        if not args.kms_container:
            parser.error("Recording needs the private KMS container")
        record(args.state.resolve(), args.output.resolve(), args.kms_container)
    summaries = verify(args.output)
    persist(args.output / "summary.json", summaries)
    print(f"{len(summaries)} ordered, fully traced blocks verified")


if __name__ == "__main__":
    main()
