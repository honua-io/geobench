"""Decide what a resumed campaign may measure again, and keep a record of every run it replaced.

A run that may hold a wrong answer is never measured again: it stays failed, and so does its
campaign. A run that was cut short is moved to superseded/ and listed with its reasons.
"""

import argparse
import json
from pathlib import Path

from k6_results import (
    EXIT_STATUS_DIRECTORY,
    answer_failures,
    integrity_failures,
)

RECORD = "superseded-runs.json"
ARCHIVE = "superseded"
WRONG_ANSWER_STATUS = 99
KEPT, REPLACED = 3, 0


def _load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _files(result):
    """Return the files that a new measurement of this run would overwrite."""
    candidates = (result, result.with_suffix(".log"), result.parent / EXIT_STATUS_DIRECTORY / result.name)
    return [path for path in candidates if path.exists()]


def may_hold_wrong_answer(result):
    """A run is clear of wrong answers only if its summary counts none, or if it left no summary at all."""
    receipt = _load(result.parent / EXIT_STATUS_DIRECTORY / result.name)
    if isinstance(receipt, dict) and receipt.get("k6_status") == WRONG_ANSWER_STATUS:
        return True
    if not result.exists() or not result.read_bytes().strip():
        return False
    summary = _load(result)
    metrics = summary.get("metrics") if isinstance(summary, dict) else None
    if not isinstance(metrics, dict) or not metrics:
        return True
    return bool(answer_failures(metrics))


def read_record(results_dir):
    path = Path(results_dir) / RECORD
    return json.loads(path.read_text()) if path.exists() else []


def supersede(result, identity):
    """Move the files of a run that was cut short out of the way and list the run."""
    files, directory = _files(result), result.parent
    reasons = integrity_failures(result) if result.exists() else ["k6 left no summary"]
    listed = read_record(directory)
    target = directory / ARCHIVE / str(len(listed) + 1)
    entry = {**identity, "reasons": reasons, "files": str(target.relative_to(directory))}
    # List the run first. An interruption between the two steps then cannot hide it.
    (directory / RECORD).write_text(json.dumps([*listed, entry], indent=2) + "\n")
    for path in files:
        destination = target / path.relative_to(directory)
        destination.parent.mkdir(parents=True, exist_ok=True)
        path.rename(destination)


def describe(entry):
    return f"`{entry['server']}/{entry['test']}/{entry['run']}`: {'; '.join(entry['reasons'])}"


def report_lines(entries):
    if not entries:
        return []
    return ["## Superseded Runs", "", "These runs were cut short and measured again.", "",
            *(f"- {describe(entry)}" for entry in entries), ""]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("--results-dir", "--server", "--test", "--run"):
        parser.add_argument(name, required=True)
    args = parser.parse_args()
    identity = {"server": args.server, "test": args.test, "run": f"run{args.run}"}
    result = Path(args.results_dir) / f"{args.server}-{args.test}-run{args.run}.json"
    if not _files(result):
        return REPLACED
    if may_hold_wrong_answer(result):
        print(f"KEPT {result.name}: it may hold a wrong answer, so it stays failed. Use a new results directory")
        return KEPT
    supersede(result, identity)
    return REPLACED


if __name__ == "__main__":
    raise SystemExit(main())
