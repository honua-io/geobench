#!/usr/bin/env python3
"""Generate a ranked Honua loss ledger from GeoBench report.json files."""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from benchmark_config import (
    OMITTED_TOTALS,
    cache_tier_mismatch,
    honua_lead_limit,
)
from error_bound import NEAR_TIE_THRESHOLD, lead_survives
from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE, require_current_budget
from error_disclosure import (
    describe_responsibility,
    describe_servers,
    responsibility,
)
from error_record import require_error_record
from lookup_rows import unscored_lookup
from superseded_runs import describe

BASELINE_SERVER = "honua"
TILE_TRACKS = {"wmts", "mvt-tiles"}
CONFIRMED_TILE_TIERS = {"warm_tile_cache", "render_per_request"}
METRICS = ("rps", "p50", "p95", "p99", "error_rate_pct")
LATENCY_METRICS = {"p50", "p95", "p99"}
TAIL_METRICS = {"p95", "p99"}
STATUS_ORDER = ("unsupported", "competitor-unsupported", "loss", "near-tie", "win", "supported", "within-error-bound",
                "diagnostic", "invalid")
NOT_LISTED_BY_DEFAULT = {"win", "supported"}

SERVER_LABELS = {
    "honua": "Honua Server",
    "geoserver": "GeoServer",
    "qgis": "QGIS Server",
}

TEST_LABELS = {
    "attribute-filter": "Attribute Filter",
    "spatial-bbox": "Spatial BBox",
    "concurrent": "Concurrent",
    "wms-getmap": "WMS GetMap",
    "wms-reprojection": "WMS Reprojection",
    "wfs-getfeature": "WFS GetFeature",
    "wfs-filtered": "WFS Filtered",
    "wms-getfeatureinfo": "WMS GetFeatureInfo",
    "wms-filtered": "WMS Filtered",
    "wmts": "WMTS",
    "wcs": "WCS",
    "geoservices-query": "GeoServices Query",
    "geoservices-query-diagnostics": "GeoServices Query Diagnostics",
    "geoservices-export": "GeoServices Export",
    "geoservices-identify": "GeoServices Identify",
}

GROUPS = {
    "attribute-filter": "Common Standards: Feature",
    "spatial-bbox": "Common Standards: Feature",
    "concurrent": "Common Standards: Feature",
    "wms-getmap": "Common Standards: Raster",
    "wms-reprojection": "Common Standards: Raster",
    "wfs-getfeature": "Secondary Standards",
    "wfs-filtered": "Secondary Standards",
    "wms-getfeatureinfo": "Secondary Standards",
    "wms-filtered": "Secondary Standards",
    "wmts": "Secondary Standards",
    "wcs": "Secondary Standards",
    "geoservices-query": "Supplemental Native Protocols",
    "geoservices-query-diagnostics": "Supplemental Native Protocols",
    "geoservices-export": "Supplemental Native Protocols",
    "geoservices-identify": "Supplemental Native Protocols",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rank Honua losses across one or more GeoBench report.json files."
    )
    parser.add_argument(
        "reports",
        nargs="+",
        type=Path,
        help="GeoBench report.json files to compare.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        help="Directory for loss-ledger.json and loss-ledger.md. Defaults to results/loss-ledger-<timestamp>.",
    )
    parser.add_argument(
        "--baseline",
        default=BASELINE_SERVER,
        help="Server id to treat as the baseline. Defaults to honua.",
    )
    parser.add_argument(
        "--competitor",
        action="append",
        dest="competitors",
        help="Competitor server id to include. May be repeated. Defaults to every non-baseline server in each report.",
    )
    parser.add_argument(
        "--near-tie-threshold",
        type=float,
        default=NEAR_TIE_THRESHOLD,
        help="Relative delta at or below this value is marked near-tie. Defaults to 0.02.",
    )
    parser.add_argument(
        "--include-wins",
        action="store_true",
        help="Include rows where the baseline wins or both servers support the request. By default only losses, near-ties, and support gaps are written.",
    )
    parser.add_argument(
        "--dedupe",
        choices=("all", "latest"),
        default="all",
        help=(
            "Row retention mode. 'all' keeps every report row; 'latest' keeps only the newest "
            "report for each baseline/competitor/test/scenario tuple before filtering wins."
        ),
    )
    parser.add_argument(
        "--max-markdown-rows",
        type=int,
        default=100,
        help="Maximum detailed rows to render in Markdown. JSON always contains every retained row.",
    )
    return parser.parse_args()


def load_report(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if "results" not in data or not isinstance(data["results"], dict):
        raise ValueError(f"{path} is not a GeoBench report.json with a results object")
    require_current_budget(data.get("run_metadata"), path)
    require_error_record(data, path)
    return data


def label_server(server: str) -> str:
    return SERVER_LABELS.get(server, server)


def label_test(test: str) -> str:
    return TEST_LABELS.get(test, test)


def confidence_for_runs(runs: int) -> str:
    if runs >= 5:
        return "high"
    if runs >= 3:
        return "medium"
    return "low"


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def metric_direction(metric: str) -> str:
    return "higher" if metric == "rps" else "lower"


def competitor_advantage(metric: str, baseline_value: float, competitor_value: float) -> float:
    """Return positive relative delta when competitor is better."""
    if metric == "rps":
        if baseline_value == 0:
            return math.inf if competitor_value > 0 else 0.0
        return (competitor_value - baseline_value) / baseline_value

    if competitor_value == 0:
        return math.inf if baseline_value > 0 else 0.0
    return (baseline_value - competitor_value) / competitor_value


def better_server(metric: str, baseline_value: float, competitor_value: float) -> str:
    if baseline_value == competitor_value:
        return "tie"
    if metric == "rps":
        return "baseline" if baseline_value > competitor_value else "competitor"
    return "baseline" if baseline_value < competitor_value else "competitor"


def classify_bottleneck(test: str, scenario: str, metric: str, status: str, tier: str | None = None) -> str:
    if status in {"unsupported", "competitor-unsupported"}:
        return "feature-gap"
    if status == "diagnostic":
        return "omitted-totals" if tier == OMITTED_TOTALS else "cache-tier"
    if test == "wms-reprojection":
        return "projection"
    if test in {"wms-getmap", "wms-filtered", "wms-getfeatureinfo", "geoservices-export", "geoservices-identify"}:
        return "renderer"
    if test == "wmts":
        return "cache-tier"
    if test == "concurrent":
        if "like" in scenario or "range" in scenario:
            return "sql"
        return "admission" if metric in TAIL_METRICS else "unknown"
    if test in {"attribute-filter", "spatial-bbox", "wfs-getfeature", "wfs-filtered", "geoservices-query", "geoservices-query-diagnostics"}:
        return "sql"
    if metric in LATENCY_METRICS:
        return "serialization"
    return "unknown"


def priority_score(row: dict[str, Any]) -> float:
    status = row["status"]
    if status == "unsupported":
        return 1_000_000.0
    if status == "competitor-unsupported":
        return 900_000.0
    if status == "near-tie":
        base = 10.0
    elif status == "loss":
        base = 100.0
    else:
        base = 0.0

    metric = row.get("metric")
    if metric == "p99":
        base *= 5
    elif metric == "p95" or metric == "error_rate_pct":
        base *= 4
    elif metric == "rps":
        base *= 3
    elif metric == "p50":
        base *= 1

    if row.get("confidence") == "high":
        base *= 1.5
    elif row.get("confidence") == "medium":
        base *= 1.0
    else:
        base *= 0.65

    advantage = row.get("competitor_advantage_ratio")
    if is_number(advantage):
        base *= 1 + max(0.0, min(float(advantage), 10.0))
    return round(base, 4)


def build_audit_index(audits: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    index: dict[tuple[str, str, str], dict[str, Any]] = {}
    for server, entries in audits.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            suite = entry.get("suite")
            request = entry.get("request")
            if not suite or request is None:
                continue
            index[(server, str(suite), str(request))] = entry
    return index


def audit_status(audit_index: dict[tuple[str, str, str], dict[str, Any]], server: str, test: str, scenario: str) -> int | None:
    entry = audit_index.get((server, test, scenario))
    if not entry:
        return None
    status = entry.get("status")
    return int(status) if isinstance(status, int) else None


@dataclass(frozen=True)
class Pairing:
    """One comparison of a competitor with the baseline in one report."""

    path: Path
    report: dict[str, Any]
    baseline: str
    competitor: str

    @property
    def servers(self) -> tuple[str, str]:
        return self.baseline, self.competitor

    def scores(self, test: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return tuple(self.report["results"][server].get(test, {}) for server in self.servers)

    def row(self, test: str, scenario: str) -> dict[str, Any]:
        """Return the fields that every ledger row of this comparison has."""
        runs = int(self.report.get("runs") or self.report.get("run_metadata", {}).get("runs") or 1)
        return {
            "group": GROUPS.get(test, "Unknown"),
            "test": test,
            "test_label": label_test(test),
            "scenario": scenario,
            "baseline_server": self.baseline,
            "baseline_label": label_server(self.baseline),
            "competitor_server": self.competitor,
            "competitor_label": label_server(self.competitor),
            "confidence": confidence_for_runs(runs),
            "runs": runs,
            "report": str(self.path),
            "report_id": self.path.parent.name,
            "timestamp": self.report.get("timestamp"),
            "dataset": self.report.get("dataset"),
        }


def support_status_row(pairing: Pairing, cell: tuple[str, str], statuses: tuple[int | None, int | None], status: str) -> dict[str, Any]:
    """Describe whether each server supports a row. A server that does not support it leaves it to the other one."""
    (test, scenario), (baseline, competitor) = cell, pairing.servers
    reasons = [gap["reason"] for gap in pairing.report.get("unsupported_cells", [])
               if gap["test"] == test and gap["server"] in pairing.servers]
    row = {
        **pairing.row(test, scenario),
        "status": status,
        "metric": "support",
        "baseline_value": statuses[0],
        "competitor_value": statuses[1],
        "winner": None,
        "metric_direction": "2xx status",
        "competitor_advantage_ratio": None,
        "competitor_advantage_pct": None,
        "bottleneck_class": "feature-gap" if status in {"unsupported", "competitor-unsupported"} else "none",
        "notes": "; ".join([f"{baseline} audit status {statuses[0]}", f"{competitor} audit status {statuses[1]}", *reasons]),
    }
    row["priority_score"] = priority_score(row)
    return row


def parse_row_time(row: dict[str, Any]) -> datetime:
    timestamp = row.get("timestamp")
    if isinstance(timestamp, str) and timestamp:
        try:
            return datetime.fromisoformat(timestamp)
        except ValueError:
            pass

    report_id = str(row.get("report_id") or "")
    match = re.match(r"^(\d{8})-(\d{6})$", report_id)
    if match:
        try:
            return datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            pass

    return datetime.min.replace(tzinfo=UTC)


def comparison(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return row["baseline_server"], row["competitor_server"], row["test"], row["scenario"]


def dedupe_latest_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep each comparison from its latest report only, so an invalid row and older scores never mix."""
    latest: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in rows:
        existing = latest.get(comparison(row))
        if existing is None or parse_row_time(row) >= parse_row_time(existing):
            latest[comparison(row)] = row
    return [row for row in rows if row["report"] == latest[comparison(row)]["report"]]


def superseded_invalid_rows(rows: list[dict[str, Any]], kept: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the failures that a newer report replaced. A rerun that passes must not hide them."""
    retained = {(row["report"], *comparison(row)) for row in kept}
    return [row for row in invalid_only(rows) if (row["report"], *comparison(row)) not in retained]


def invalid_row(pairing: Pairing, verdict: dict[str, Any]) -> dict[str, Any]:
    """Report a comparison in which a server exceeded the error budget. It has no winner."""
    row = support_status_row(pairing, (verdict["test"], verdict["scenario"]), (None, None), "invalid")
    row.update(metric="all", winner=None, metric_direction=None, responsible=verdict["responsible"],
               explicit_errors=verdict["explicit_errors"], notes="; ".join(verdict["reasons"]))
    return row


def bounded_lead(metric: str, near_tie_threshold: float, rows: tuple[dict[str, Any], dict[str, Any]]) -> str | None:
    """Return why explicit errors could explain the lead of the first row over the second, or None."""
    leader, other = rows
    if "error_bound" not in leader or lead_survives(
            metric, (leader["error_bound"][metric], float(other[metric])), near_tie_threshold):
        return None
    level = " on its concurrency level" if leader.get("level_errors") else ""
    return (f"the lead is within the error bound: {format_value(leader[metric])} could be "
            f"{format_value(leader['error_bound'][metric])} without the leader's explicit errors{level}")


def error_disclosure(scenarios: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Return the explicit errors of both servers, those of a whole level for its workloads, if either had any."""
    counts = {server: row.get("level_errors", row["explicit_errors"]) for server, row in scenarios.items()
              if "explicit_errors" in row}
    return counts if any(value["errors"] for value in counts.values()) else {}


def unsupported_row(pairing: Pairing, cell: tuple[str, str], statuses: tuple[int | None, int | None]) -> dict[str, Any]:
    """Report a row that only one server scored. The configuration must name the other one as unsupported."""
    test, scenario = cell
    scored = [scenario in rows for rows in pairing.scores(test)]
    missing = pairing.servers[scored.index(False)]
    if (missing, test) not in {(gap["server"], gap["test"]) for gap in pairing.report.get("unsupported_cells", [])}:
        raise ValueError(f"{pairing.path}: no score and no unsupported cell for {missing}/{test}/{scenario}")
    shown = tuple(200 if has_score and status is None else status for has_score, status in zip(scored, statuses, strict=True))
    return support_status_row(pairing, cell, shown, "competitor-unsupported" if scored[0] else "unsupported")


@dataclass(frozen=True)
class LeadLimits:
    """The settings of a track that can explain a lead without a faster server."""

    # Only tiers confirmed by sampled headers can exclude a row. Otherwise the
    # tier is unknown and every loss stands, whatever the plan declares.
    mismatch: str | None
    # Without a header that confirms both tiers, a cache may explain a
    # Honua lead or a tie. It never excuses a Honua loss.
    unconfirmed: bool
    # Only Honua has these settings. They can explain a lead, never excuse a loss.
    assisted: tuple[str, str] | None

    @classmethod
    def of(cls, pairing: Pairing, test: str) -> LeadLimits:
        metadata = pairing.report.get("run_metadata", {})
        tiers = metadata.get("confirmed_tile_cache_tiers", {}).get(test, {})
        confirmed = {server for server, tier in tiers.items() if tier in CONFIRMED_TILE_TIERS}
        return cls(
            mismatch=cache_tier_mismatch({server: tiers[server] for server in pairing.servers if server in tiers}),
            unconfirmed=test in TILE_TRACKS and not set(pairing.servers) <= confirmed,
            assisted=honua_lead_limit(metadata, test) if "honua" in pairing.servers else None)

    def diagnostic(self, metric: str, leader: str, near_tie: bool) -> str | None:
        """Return why a setting excludes a metric from wins and losses, or None."""
        honua_may_gain = leader == "honua" or near_tie
        if self.assisted and honua_may_gain:
            return self.assisted[1]
        # A cache explains speed, never a failed request.
        if metric == "error_rate_pct":
            return None
        if self.unconfirmed and honua_may_gain:
            return "cache tier unconfirmed: response headers do not confirm the tile cache tier of both servers"
        return self.mismatch


def metric_row(pairing: Pairing, cell: tuple[str, str, str], limits: LeadLimits, near_tie_threshold: float) -> dict[str, Any] | None:
    """Compare one metric that both servers scored. Return None if either value is missing."""
    test, scenario, metric = cell
    scored = dict(zip(pairing.servers, (rows[scenario] for rows in pairing.scores(test)), strict=True))
    values = [row.get(metric) for row in scored.values()]
    if not all(map(is_number, values)):
        return None
    advantage = competitor_advantage(metric, *map(float, values))
    near_tie = (abs(advantage) if is_number(advantage) else math.inf) <= near_tie_threshold
    baseline, competitor = pairing.servers
    leader, other = (competitor, baseline) if better_server(metric, *map(float, values)) == "competitor" else (baseline, competitor)
    note = unscored_lookup(pairing.report["run_metadata"], test, scored) or limits.diagnostic(metric, leader, near_tie)
    if note:
        status, winner, advantage = "diagnostic", None, None
    elif near_tie:
        status, winner = "near-tie", "tie"
    elif note := bounded_lead(metric, near_tie_threshold, (scored[leader], scored[other])):
        status, winner = "within-error-bound", None
    else:
        status, winner = "loss" if leader == competitor else "win", leader
    tier, reason = limits.assisted or (None, None)
    row = {
        **pairing.row(test, scenario),
        "status": status,
        "metric": metric,
        "baseline_value": values[0],
        "competitor_value": values[1],
        "winner": winner,
        "metric_direction": metric_direction(metric),
        "competitor_advantage_ratio": round(advantage, 6) if is_number(advantage) else None,
        "competitor_advantage_pct": round(advantage * 100, 2) if is_number(advantage) else None,
        "bottleneck_class": classify_bottleneck(test, scenario, metric, status, tier),
        "cache_tier": tier,
        "explicit_errors": error_disclosure(scored),
        "notes": note or reason,
    }
    row["priority_score"] = priority_score(row)
    return row


def scored_rows(pairing: Pairing, cell: tuple[str, str], near_tie_threshold: float) -> list[dict[str, Any]]:
    """Compare every metric of a row that both servers scored. Errors within the budget are disclosed, not scored."""
    test, scenario = cell
    limits = LeadLimits.of(pairing, test)
    classified = "explicit_errors" in pairing.scores(test)[0][scenario]
    rows = (metric_row(pairing, (test, scenario, metric), limits, near_tie_threshold) for metric in METRICS
            if not (classified and metric == "error_rate_pct"))
    return [row for row in rows if row]


def compare_servers(pairing: Pairing, near_tie_threshold: float) -> list[dict[str, Any]]:
    """Return the rows of one comparison. A row that both servers scored always appears, whatever its shape audit says."""
    verdicts = [row for row in pairing.report["invalid_rows"] if set(row["servers"]) == set(pairing.servers)]
    invalid = {(row["test"], row["scenario"]) for row in verdicts}
    rows = [invalid_row(pairing, row) for row in verdicts]
    audits = build_audit_index(pairing.report.get("response_shape_audits", {}))
    tests = sorted({test for server in pairing.servers for test in pairing.report["results"][server]})
    for test in tests:
        limits, scores = LeadLimits.of(pairing, test), pairing.scores(test)
        for scenario in sorted({*scores[0], *scores[1]}):
            cell = test, scenario
            if cell in invalid:
                continue
            statuses = tuple(audit_status(audits, server, test, scenario) for server in pairing.servers)
            if not all(scenario in rows_of_server for rows_of_server in scores):
                rows.append(unsupported_row(pairing, cell, statuses))
                continue
            if all(status is not None and 200 <= status < 300 for status in statuses) and not (
                    limits.mismatch or limits.assisted or limits.unconfirmed):
                rows.append(support_status_row(pairing, cell, statuses, "supported"))
            rows.extend(scored_rows(pairing, cell, near_tie_threshold))
    return rows


def compare_report(
    report_path: Path,
    report: dict[str, Any],
    baseline: str,
    competitors: list[str] | None,
    near_tie_threshold: float,
    include_wins: bool,
) -> list[dict[str, Any]]:
    results = report["results"]
    others = competitors or [server for server in sorted(results) if server != baseline]
    return [row for competitor in others if baseline in results and competitor in results
            for row in compare_servers(Pairing(report_path, report, baseline, competitor), near_tie_threshold)]


def format_value(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.1f}" if abs(value) >= 10 else f"{value:.3g}"
    return str(value)


def markdown_table(rows: list[list[str]]) -> list[str]:
    if not rows:
        return []
    widths = [max(len(str(row[index])) for row in rows) for index in range(len(rows[0]))]
    lines = []
    header = rows[0]
    lines.append("| " + " | ".join(str(value).ljust(widths[index]) for index, value in enumerate(header)) + " |")
    lines.append("| " + " | ".join("-" * widths[index] for index in range(len(header))) + " |")
    for row in rows[1:]:
        lines.append("| " + " | ".join(str(value).ljust(widths[index]) for index, value in enumerate(row)) + " |")
    return lines


def invalid_only(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row["status"] == "invalid"]


def ledger_record(metadata: dict[str, Any], rows: list[dict[str, Any]], superseded: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "metadata": metadata,
        "summary": dict(Counter(row["status"] for row in rows)),
        "invalid_by_responsible_server": responsibility(invalid_only(rows)),
        "superseded_invalid_by_responsible_server": responsibility(superseded),
        "superseded_invalid_rows": superseded,
        "rows": rows,
    }


def superseded_lines(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return []
    return ["", "## Superseded Invalid Rows", "",
            "A newer report replaced these failures. They count apart from the invalid rows above.", "",
            describe_responsibility(rows), "",
            *(f"- `{row['test']}/{row['scenario']}` in `{row['report_id']}`: {row['notes']}" for row in rows)]


NOTES = (
    "- Positive gap means the competitor is better for that metric.",
    "- `unsupported` rows mean that Honua does not run the track in this configuration, so only the competitor has a result.",
    ("- `competitor-unsupported` rows mean that the competitor does not run the track, by configuration or because a probe before "
     "the load showed that it ignores a parameter. Only Honua has a result, and it is not a win. A row that both servers scored "
     "is always compared."),
    ("- `diagnostic` tile rows have different cache tiers on the two servers. Sampled response headers showed cache hits on "
     "one and an explicit cache miss for every sample on the other. They have no winner or gap. Explicit errors are always listed. "
     "If headers confirm no tier for either server, contradict its declaration or are missing, Honua's losses are listed and its "
     "leads and near-ties are `diagnostic`."),
    ("- `cache_assisted` rows ran with Honua's remembered table totals on. A Honua lead or near-tie is `diagnostic` "
     "with the reason in `notes`. Losses are listed. `unverified` rows follow the same rule: the container receipt or the "
     "table total probe is missing or failed."),
    ("- `omitted_totals` rows come from a diagnostic configuration in which Honua left out page totals that GeoServer counts "
     "for every page. They follow the same rule."),
    ("- `invalid` rows had a server over the explicit error budget. They have no winner, and the summary counts them "
     "for each responsible server. The other server's measurement stays in the report. "
     "Errors within the budget are listed for each server and are not scored."),
    ("- `within-error-bound` rows have a leader with explicit errors. Its lead shrinks to a near-tie or less when each "
     "error of its clients is charged the longest latency, so the row has no winner. The workloads of a concurrency "
     "level share its clients, so their rows list and charge the errors of the whole level."),
    ("- `diagnostic` map lookup rows had answers that were not checked against the pinned fixture, or correct answers without "
     "a feature. They have no winner on either side."),
    "- `supported` rows record that both servers answered the audit request. They have no winner.",
    ("- `Superseded Invalid Rows` appear with `--dedupe latest`. They are failures whose comparison has a newer report."),
    "- JSON output contains all retained rows, even when Markdown is truncated.",
)


def report_settings(metadata: dict[str, Any]) -> list[str]:
    return [
        "# GeoBench Loss Ledger", "",
        f"Generated: {metadata['generated_at']}",
        f"Baseline: `{metadata['baseline']}`",
        f"Near-tie threshold: `{metadata['near_tie_threshold']}`",
        f"Row retention: `{metadata['dedupe']}`", "",
        "## Reports", "",
        *(f"- `{report}`" for report in metadata["reports"]),
    ]


def ranked_row(index: int, row: dict[str, Any]) -> list[str]:
    gap = row.get("competitor_advantage_pct")
    return [
        str(index),
        row["status"],
        format_value(row["priority_score"]),
        row["confidence"],
        row["report_id"],
        row["test"],
        row["scenario"],
        row["metric"],
        format_value(row["baseline_value"]),
        f"{row['competitor_label']} {format_value(row['competitor_value'])}",
        "-" if gap is None else f"{gap:+.2f}%",
        row["bottleneck_class"],
        describe_servers(row.get("explicit_errors") or {}) or "-",
    ]


def ranked_lines(rows: list[dict[str, Any]], limit: int) -> list[str]:
    lines = ["", "## Ranked Rows", ""]
    if not rows:
        return [*lines, "No losses, near-ties, or support gaps found."]
    if len(rows) > limit:
        lines += [f"The table shows {limit} of {len(rows)} rows. The JSON output holds them all.", ""]
    header = ["Rank", "Status", "Score", "Confidence", "Report", "Row", "Scenario", "Metric", "Honua", "Competitor", "Gap",
              "Class", "Explicit errors"]
    return lines + markdown_table([header, *(ranked_row(index, row) for index, row in enumerate(rows[:limit], start=1))])


def render_markdown(ledger: dict[str, Any]) -> str:
    """Render loss-ledger.md from the content of loss-ledger.json alone, so that a publication can render it again."""
    metadata, rows = ledger["metadata"], ledger["rows"]
    counts = Counter(row["status"] for row in rows)
    statuses = [[status, str(counts[status])] for status in STATUS_ORDER if counts.get(status)]
    lines = [*report_settings(metadata), "", "## Summary", "", *markdown_table([["Status", "Count"], *statuses]),
             "", describe_responsibility(invalid_only(rows)), *ranked_lines(rows, metadata["max_markdown_rows"])]
    if invalid := invalid_only(rows):
        lines.extend(["", "## Invalid Rows", ""])
        lines.extend(f"- `{row['test']}/{row['scenario']}` in `{row['report_id']}`: {row['notes']}" for row in invalid)
    lines.extend(superseded_lines(ledger["superseded_invalid_rows"]))
    if runs := ledger["superseded_runs"]:
        lines.extend(["", "## Superseded Runs", "", "These runs were cut short and measured again.", "",
                      *(f"- `{run['report_id']}` {describe(run)}" for run in runs)])
    return "\n".join([*lines, "", "## Notes", "", *NOTES, ""])


def main() -> int:
    args = parse_args()
    generated_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    output_dir = args.output_dir
    if output_dir is None:
        output_dir = Path("results") / f"loss-ledger-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
    output_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    superseded_runs: list[dict[str, Any]] = []
    report_paths: list[str] = []
    for report_path in args.reports:
        report_path = report_path.resolve()
        report_paths.append(str(report_path))
        report = load_report(report_path)
        superseded_runs.extend({"report_id": report_path.parent.name, **run} for run in report.get("superseded_runs", []))
        rows.extend(
            compare_report(
                report_path,
                report,
                args.baseline,
                args.competitors,
                args.near_tie_threshold,
                args.include_wins,
            )
        )

    kept = dedupe_latest_rows(rows) if args.dedupe == "latest" else rows
    superseded = superseded_invalid_rows(rows, kept)
    rows = kept if args.include_wins else [row for row in kept if row["status"] not in NOT_LISTED_BY_DEFAULT]

    rows.sort(
        key=lambda row: (
            -float(row["priority_score"]),
            row["status"],
            row["report_id"],
            row["test"],
            row["scenario"],
            row["metric"],
        )
    )

    metadata = {
        "generated_at": generated_at,
        "baseline": args.baseline,
        "competitors": args.competitors,
        BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE,
        "near_tie_threshold": args.near_tie_threshold,
        "include_wins": args.include_wins,
        "dedupe": args.dedupe,
        "max_markdown_rows": args.max_markdown_rows,
        "reports": report_paths,
    }
    data = json.dumps({**ledger_record(metadata, rows, superseded), "superseded_runs": superseded_runs}, indent=2) + "\n"
    (output_dir / "loss-ledger.json").write_text(data, encoding="utf-8")
    (output_dir / "loss-ledger.md").write_text(render_markdown(json.loads(data)), encoding="utf-8")

    print(f"Wrote {output_dir / 'loss-ledger.json'}")
    print(f"Wrote {output_dir / 'loss-ledger.md'}")
    print(f"Rows: {len(rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
