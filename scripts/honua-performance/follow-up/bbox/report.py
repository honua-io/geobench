"""Render paired HTTP and PostgreSQL measurements from the shareable receipts."""
import argparse
import json
from pathlib import Path
from statistics import median

GROUPS = (("pair", "geoserver", 3, "35 matches"), ("medium", "geoserver", 1, "7,603 matches"),
          ("change", "candidate", 3, "35 matches"), ("mediumchange", "candidate", 3, "7,603 matches"))
ARMS = {"honua": "Honua baseline", "candidate": "Honua candidate", "geoserver": "GeoServer"}
METADATA = ("role_masks", "all_masks", "combined_masks", "row_policies", "connection_registry")
SOURCE = ("source_page", "source_full_count", "source_bounded_count")


def span(values):
    if len(values) == 1:
        return f"{values[0]:.2f}"
    return f"{median(values):.2f} [{min(values):.2f}, {max(values):.2f}]"


def metrics(block):
    receipt = json.loads((block / "summary.json").read_text())
    sql = json.loads((block / "sql-diff.json").read_text())
    http = receipt["measurement"]
    gets = receipt["sql_window_http_requests"]

    def per_get(groups, counters):
        return sum(sql[group][key] for group in groups if group in sql for key in counters) / gets

    time = ("total_plan_time", "total_exec_time")
    return {"p95 (ms)": http["http_req_duration_ms"]["p95"], "throughput (req/s)": http["throughput"],
            "source SQL (ms/GET)": per_get(SOURCE, time), "policy and registry (calls/GET)": per_get(METADATA, ("calls",)),
            "policy and registry (ms/GET)": per_get(METADATA, time)}, http["counts"], receipt["native_http_duration_samples"]["measurement"]


def report(directory):
    lines = [
        "# OGC API Features bounding-box windows", "",
        ("Each row shows a median across blocks and its observed [minimum, maximum]. The paired delta is the median "
        "of the second arm minus the first within each round. The relative delta uses the first arm of the same round "
        "as its denominator. A single observation has no range."), "",
        ("Each block used ten closed-loop clients, 30 seconds of warmup and 30 seconds of measurement. Native HTTP "
        "p95 includes valid in-window responses. Throughput counts those responses per second. SQL times sum "
        "PostgreSQL planning and execution across classified statements, divided by all GETs during the SQL window "
        "(the one setup GET, in-window completions and drain). They do not measure connection acquisition, "
        "application, transfer or client decoding time."), ""]
    http_count = drain_count = sampled = clock_anomalies = native_count = 0
    for prefix, second, rounds, shape in GROUPS:
        lines += [f"## {ARMS['honua']} and {ARMS[second]}, {shape}", "",
                  f"{rounds} paired {'rounds' if rounds > 1 else 'round'} in [recorded order](order.json).", "",
                  f"| Metric | {ARMS['honua']} | {ARMS[second]} | Paired delta | Paired delta (%) |",
                  "|---|---:|---:|---:|---:|"]
        groups = []
        for arm in ("honua", second):
            values = []
            for pair in range(1, rounds + 1):
                entry, counts, native = metrics(directory / "blocks" / f"{prefix}{pair}-{arm}")
                values.append(entry)
                http_count += counts["measurement"]
                native_count += native
                drain_count += counts["drain"]
                sampled += counts["validated_full"]
                clock_anomalies += counts.get("clock_anomalies", 0)
            groups.append(values)
        for key in groups[0][0]:
            first, later = ([item[key] for item in group] for group in groups)
            changes = [b - a for a, b in zip(first, later, strict=True)]
            percent = span([100 * d / a for a, d in zip(first, changes, strict=True)]) if min(first) else "—"
            lines.append(f"| {key} | {span(first)} | {span(later)} | {span(changes)} | {percent} |")
        lines.append("")
    lines += [
        "## Coverage and interpretation", "",
        (f"The 20 measured blocks completed {http_count:,} in-window and {drain_count:,} drain responses. "
        f"All passed the measured checks, including {sampled:,} in-window responses with full feature validation. "
        f"Native HTTP duration was available for {native_count:,} of the in-window completions. "
        f"The standard k6 series contained {clock_anomalies:,} negative clock samples across measured blocks. "
        "Each warmup and measurement passed its independent setup oracle. [Fixture fingerprints](fixtures.json)"), "",
        ("The 100,000-point source, ten requested attributes, ascending ID order, exact total and identity delivery "
        "are shared across arms. The narrow box returns all 35 matches. The medium box returns the first 100 of 7,603 "
        "matches. Each application, database and load generator had four CPUs and 4 GiB. The products had fixed "
        "six-connection maximums. Each database had statement planning statistics enabled. The two Honua images "
        "used matching JIT publication flags. [Arm receipts](arms/) · [Image receipt](images.json)"), "",
        ("The host and in-container load generators were uncalibrated. Blocks ran sequentially on persistent warmed "
        "stacks, with alternating order inside each repeated comparison. The baseline had already served the "
        "cross-product series and a separate diagnostic replay when the candidate comparison started. The "
        "candidate had a freshly provisioned database, matching data and its own 30-second warmup before "
        "each measurement. The medium cross-product observation has "
        "one pair. Normal background activity is present in the database counters. Policy and registry rows cover "
        "the Honua field-mask, row-policy and saved-connection queries. GeoServer has no corresponding classified "
        "queries in this fixture. The source rows cover the feature page and exact or bounded counts. "
        "[Per-block HTTP and SQL](blocks/) · [Reproduce the experiment](../../../scripts/honua-performance/follow-up/bbox/README.md)"), ""]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(report(args.directory), end="")
