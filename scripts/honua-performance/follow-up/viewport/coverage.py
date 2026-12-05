#!/usr/bin/env python3
"""Count arrival boxes whose ordered 100-feature page and lookahead fit in the ID prefix."""

import argparse
import json
import runpy
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("seed", type=Path)
parser.add_argument("boxes", type=Path)
args = parser.parse_args()
fixture = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "http-read/verify-pages.py")
)["fixture"]
boxes = json.loads(args.boxes.read_text())
if len(boxes) != 4000:
    raise ValueError(f"Expected 4,000 viewport arrivals, got {len(boxes)}")

for name, clustered in (("original", False), ("geographic", True)):
    points = [(row[3], row[4]) for _, row in fixture(args.seed, clustered)[:2048]]
    counts = {
        "all": [0, 0],
        "up_to_2_deg": [0, 0],
        "2_to_5_deg": [0, 0],
        "over_5_deg": [0, 0],
    }
    for xmin, ymin, xmax, ymax in boxes:
        enough = sum(xmin <= x <= xmax and ymin <= y <= ymax for x, y in points) >= 101
        width = round(xmax - xmin, 4)
        bucket = (
            "up_to_2_deg"
            if width <= 2
            else "2_to_5_deg"
            if width <= 5
            else "over_5_deg"
        )
        for key in ("all", bucket):
            counts[key][0] += 1
            counts[key][1] += enough
    for widths, (total, hits) in counts.items():
        print(
            json.dumps(
                {
                    "layout": name,
                    "widths": widths,
                    "viewports": total,
                    "sufficient_prefix": hits,
                    "fallback": total - hits,
                }
            )
        )
