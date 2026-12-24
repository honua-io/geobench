"""Package the k6 summaries of a campaign in one file, so a publication can derive its rows again."""

import json
from pathlib import Path

from k6_results import exit_status, record_exit_status

ARCHIVE = "k6-summaries.json"


def archive(results_dir, names):
    """Return each summary with the exit code of the run that wrote it. Point streams are too large to package."""
    packaged = {}
    for name in sorted(names):
        path = Path(results_dir) / name
        try:
            packaged[name] = {"k6_status": exit_status(path), "summary": json.loads(path.read_text())}
        except (OSError, json.JSONDecodeError):
            continue
    return packaged


def write_archive(results_dir, names):
    # The packaged summaries stay compact: a campaign can have 100 of them.
    (Path(results_dir) / ARCHIVE).write_text(json.dumps(archive(results_dir, names), separators=(",", ":")) + "\n")


def restore(packaged, directory):
    """Write packaged summaries and their exit codes back as the runner left them."""
    for name, entry in packaged.items():
        if Path(name).name != name:
            raise ValueError(f"unsafe k6 summary name: {name}")
        path = Path(directory) / name
        path.write_text(json.dumps(entry["summary"]))
        record_exit_status(path, entry["k6_status"])
