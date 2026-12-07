"""Write per-pair HTTP and request-stage timings from a verified equality campaign."""
import argparse
import csv
import json
from pathlib import Path


def export(summary, output):
    blocks = json.loads(summary.read_text())
    with output.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["clients", "pair", "arm", "metric", "mean", "p95", "slowest_http_5pct_mean"])
        for block in blocks:
            if block["round"] == 0:
                continue
            key = [block["clients"], block["round"], block["mode"]]
            for metric in ("rps", "provider_calls", "observed_kms_decrypts", "requests"):
                writer.writerow([*key, metric, block[metric], "", ""])
            for name, values in ({"http_ms": block["http_ms"], "http_minus_app_ms": block["http_minus_app_ms"]}
                                 | block["exclusive_ms"] | block["inclusive_ms"]).items():
                writer.writerow([*key, name, values["mean"], values["p95"], values.get("tail_mean", "")])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    export(args.summary, args.output)
