#!/usr/bin/env python3
"""Compare the actual WCS primary raster metadata query against three NoData lookup variants."""
import argparse
import json
import re
from pathlib import Path

from experiment import sql, write_json
from replay_http import delta, table_snapshot


def pooled_controls(db, layer, arms, expected):
    # Keep the PostGIS library and catalog cache loaded, as in a pooled server connection.
    commands = []
    for i, arm in enumerate(arms):
        query = Path(__file__).with_name(arm + ".sql").read_text()
        commands.append(f"PREPARE p{i}(integer) AS SELECT row_to_json(t) FROM ({query}) AS t;")
    commands.append(r"\timing on")
    schedule = []
    for pair in range(5):
        offset = max(0, pair - 1)
        for arm in arms[offset:] + arms[:offset]:
            schedule.append((pair, arm))
            commands.append(f"EXECUTE p{arms.index(arm)}({layer});")
    lines = sql(db, "\n".join(commands)).splitlines()
    assert len(lines) == 2 * len(schedule), lines
    samples = []
    for i, (pair, arm) in enumerate(schedule):
        metadata, timing = lines[2 * i:2 * i + 2]
        assert json.loads(metadata) == expected
        elapsed = float(re.match(r"^Time: ([0-9.]+) ms", timing)[1])
        samples.append({"pair": pair, "warmup": pair == 0, "arm": arm, "psql_execute_ms": elapsed})
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    layer = int(sql(args.db, "SELECT layer_id FROM honua.raster_data WHERE name='bench_raster'"))
    outcomes = []
    expected = None
    arms = ("primary-info", "primary-info-block", "primary-info-bandmetadata", "primary-info-singleband")
    def observe(arm, pair):
        query = Path(__file__).with_name(arm + ".sql").read_text()
        before = table_snapshot(args.db)
        result = sql(args.db, f"PREPARE p(integer) AS SELECT row_to_json(t) FROM ({query}) AS t;\n"
                     f"\\timing on\nEXECUTE p({layer});")
        metadata, timing = result.splitlines()
        elapsed = float(re.match(r"^Time: ([0-9.]+) ms", timing)[1])
        sample = {"pair": pair, "warmup": pair == 0, "arm": arm, "psql_execute_ms": elapsed,
                  "table_delta": delta(before, table_snapshot(args.db))}
        return json.loads(metadata), sample

    for pair in range(5):
        offset = max(0, pair - 1)
        for arm in arms[offset:] + arms[:offset]:
            row, sample = observe(arm, pair)
            if expected is None:
                expected = row
            assert row == expected, (arm, row)
            outcomes.append(sample)

    grid_only = []
    for pair in range(5):
        row, sample = observe("primary-info-grid-only", pair)
        assert row == {**expected, "nodata_value": None, "uniform_nodata": False}, row
        grid_only.append(sample)
    write_json(args.output, {"layer": layer, "verified_common_metadata_row": expected, "runs": outcomes,
                             "grid_only_diagnostic": grid_only,
                             "single_backend_runs": pooled_controls(args.db, layer, arms, expected)})


if __name__ == "__main__":
    main()
