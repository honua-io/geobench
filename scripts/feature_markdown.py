"""Render report.md of a feature campaign from campaign.json and report.json alone, so that a publication can render it again."""

import json

from error_budget import describe_counts
from feature_error_budget import failed_cells_by_scenario, report_lines

HEADER = ("| Scenario | Server | Repetition | Offered req/s | Valid req/s | p50 ms | p95 ms | p99 ms | HTTP p50 ms | HTTP p95 ms "
          "| HTTP p99 ms | Late | Dropped |")
QUANTILES = ("p50", "p95", "p99")


def _setting_lines(campaign, report):
    headline = report["dataset"] if campaign.get("corpus_key") == "v2" else "100K points"
    lines = [f"GeoBench {campaign['mode']}: {headline}, {campaign['profile']}", "",
             f"Valid: {report['valid']}. Publishable: {report['publishable']}.", "",
             f"Server/database budget (each): {json.dumps(report['server_database_budget'], sort_keys=True)}.",
             f"Generator budget (same for both products): {json.dumps(report['generator_budget'], sort_keys=True)}.", ""]
    if "v2_ogc_work_mem_mib" in report:
        lines += [f"OGC v2 specifies PostgreSQL `work_mem` of {report['v2_ogc_work_mem_mib']} MiB on each database.", ""]
    if "cache_tier" in report:
        lines += [(f"Cache tier: `{report['cache_tier']}`. {report['cache_tier_reason']}. "
                   "These rows are diagnostic and never a win over the other server."), ""]
    return lines


def _verdict_lines(campaign, report):
    lines = [f"- {reason}" for reason in dict.fromkeys(report["publication_failures"])]
    lines += [f"- unsupported in pair {gap['repetition']}: {gap['reason']} ({', '.join(gap['requests'])})"
              for gap in report.get("unsupported_requests", [])]
    lines += report_lines(report["scenarios"], failed_cells_by_scenario(campaign, report["attempts"]), report.get("invalid_rows", []))
    lines += [f"- no lead in `{scenario}` for {', '.join(metrics)}: it is within the error bound of the leading server"
              for scenario, metrics in report.get("leads_within_error_bound", {}).items()]
    if shapes := report.get("query_plan_shapes"):
        lines += ["", "Preflight query plans (auto_explain, diagnostic):", *(f"- {shape}" for shape in shapes)]
    return lines


def _measurement(row):
    latency, http = row["latency_ms"], row.get("http_req_duration_ms")
    cells = [str(row["repetition"]), str(row.get("offered_rate") or "closed loop"), f"{row['throughput']:.2f}",
             *(f"{latency[name]:.2f}" for name in QUANTILES), *(f"{http[name]:.2f}" if http else "n/a" for name in QUANTILES),
             str(row["counts"].get("drain", 0)), str(row["counts"].get("dropped", 0))]
    return " | ".join(cells)


def _table_lines(scenarios):
    lines = ["", HEADER, "|---|---|" + "---:|" * 11]
    for scenario, servers in scenarios.items():
        for server, data in servers.items():
            if data.get("status") == "failed":
                lines.append(f"| {scenario} | {server} | all | failed: {describe_counts(data['explicit_errors'])} explicit errors |"
                             + " — |" * 9)
                continue
            lines += [f"| {scenario} | {server} | {_measurement(row)} |" for row in data["repetitions"]]
    return lines


def render_feature_report(campaign, report):
    lines = [*_setting_lines(campaign, report), *_verdict_lines(campaign, report), *_table_lines(report["scenarios"]), "",
             ("Per-repetition medians, ranges, paired ratios, failures and warmup/drain accounting are in report.json. "
              "No combined percentile or cross-protocol winner is computed.")]
    return "\n".join(lines) + "\n"
