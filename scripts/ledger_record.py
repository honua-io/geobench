"""Refuse a loss ledger whose rows for a report, totals or Markdown do not follow from that report."""

import json
import runpy
from collections import Counter
from pathlib import Path

from error_disclosure import responsibility

LEDGER = runpy.run_path(str(Path(__file__).with_name("generate-loss-ledger.py")))
SOURCE = "loss-ledger.json"
render_markdown = LEDGER["render_markdown"]


def _canonical(rows):
    return sorted(json.dumps(row, sort_keys=True) for row in rows)


def _require_totals(ledger):
    """Count every total again from the listed rows."""
    rows, superseded = ledger.get("rows", []), ledger.get("superseded_invalid_rows", [])
    if (ledger.get("invalid_by_responsible_server") != responsibility(LEDGER["invalid_only"](rows))
            or ledger.get("superseded_invalid_by_responsible_server") != responsibility(superseded)):
        raise ValueError(f"{SOURCE} does not count its invalid and superseded rows by responsible server")
    if ledger.get("summary") != dict(Counter(row["status"] for row in rows)):
        raise ValueError(f"{SOURCE} has summary totals that differ from its rows")


def _require_settings(metadata, servers):
    """A ledger chooses which wins to list, never what counts as a loss."""
    baseline, threshold = LEDGER["BASELINE_SERVER"], LEDGER["NEAR_TIE_THRESHOLD"]
    others, compared = servers - {baseline}, metadata.get("competitors")
    if metadata.get("baseline") != baseline or metadata.get("near_tie_threshold") != threshold:
        raise ValueError(f"{SOURCE} must compare {baseline} with a near-tie threshold of {threshold}")
    if compared is not None and set(compared) != others:
        raise ValueError(f"{SOURCE} must compare {baseline} with every other server of the report: {', '.join(sorted(others))}")


def _rows_of(metadata, report, run_id):
    """Compare the servers of a report again under the published settings."""
    paths = [path for path in map(Path, metadata.get("reports", [])) if path.parent.name == run_id]
    if len(paths) != 1 or not isinstance(report.get("results"), dict):
        raise ValueError(f"{SOURCE} does not contain the run {run_id}")
    _require_settings(metadata, set(report["results"]))
    rows = LEDGER["compare_report"](paths[0], report, LEDGER["BASELINE_SERVER"], None,
                                    LEDGER["NEAR_TIE_THRESHOLD"], metadata["include_wins"])
    if not rows:
        raise ValueError(f"{SOURCE} does not compare the servers of the run {run_id}")
    return [row for row in rows if metadata["include_wins"] or row["status"] not in LEDGER["NOT_LISTED_BY_DEFAULT"]]


def require_ledger_record(ledger, report, run_id):
    """Require the rows that compare_report derives. Only a newer report may replace a comparison, as a whole."""
    _require_totals(ledger)
    metadata, comparison = ledger["metadata"], LEDGER["comparison"]
    expected = _rows_of(metadata, report, run_id)
    listed, superseded = ([row for row in ledger[name] if row["report_id"] == run_id]
                          for name in ("rows", "superseded_invalid_rows"))
    replaced = {comparison(row) for row in expected} - {comparison(row) for row in listed}
    replaceable = metadata["dedupe"] == "latest" and len(metadata["reports"]) > 1
    if ((replaced and not replaceable)
            or _canonical(listed) != _canonical(row for row in expected if comparison(row) not in replaced)
            or _canonical(superseded) != _canonical(
                row for row in LEDGER["invalid_only"](expected) if comparison(row) in replaced)):
        raise ValueError(f"{SOURCE} lists rows that differ from report.json")
    runs = [run for run in ledger.get("superseded_runs", []) if run["report_id"] == run_id]
    if runs != [{"report_id": run_id, **run} for run in report.get("superseded_runs", [])]:
        raise ValueError(f"{SOURCE} lists superseded runs that differ from report.json")
