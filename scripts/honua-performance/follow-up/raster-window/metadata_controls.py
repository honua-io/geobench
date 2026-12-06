#!/usr/bin/env python3
"""Compare the actual WCS primary raster metadata query against three NoData lookup variants."""
import argparse
import json
import re
from pathlib import Path

from experiment import sql, write_json
from replay_http import delta, table_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    layer = int(sql(args.db, "SELECT layer_id FROM honua.raster_data WHERE name='bench_raster'"))
    outcomes = []
    expected = None
    arms = ("primary-info", "primary-info-block", "primary-info-bandmetadata", "primary-info-singleband")
    for pair in range(5):
        offset = max(0, pair - 1)
        for arm in arms[offset:] + arms[:offset]:
            query = Path(__file__).with_name(arm + ".sql").read_text()
            before = table_snapshot(args.db)
            result = sql(args.db, f"PREPARE p(integer) AS SELECT row_to_json(t) FROM ({query}) AS t;\n"
                         f"\\timing on\nEXECUTE p({layer});")
            metadata, timing = result.splitlines()
            elapsed = float(re.match(r"^Time: ([0-9.]+) ms", timing)[1])
            row = json.loads(metadata)
            if expected is None:
                expected = row
            assert row == expected, (arm, row)
            outcomes.append({"pair": pair, "warmup": pair == 0, "arm": arm, "psql_execute_ms": elapsed,
                             "table_delta": delta(before, table_snapshot(args.db))})
    write_json(args.output, {"layer": layer, "verified_common_metadata_row": expected, "runs": outcomes})


if __name__ == "__main__":
    main()
