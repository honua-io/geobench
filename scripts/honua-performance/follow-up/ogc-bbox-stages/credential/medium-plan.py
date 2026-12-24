"""Capture PostgreSQL's actual page and count plans after warming the application pool."""
import argparse
import http.client
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from feature_sql_evidence import SOURCE_SCAN, explained_plans, validate_source_trace
from postgres_statement_log import HEADER, executed_records, query_tokens, relations

SPATIAL = re.compile(r'\b(?:Index Cond|Filter|Recheck Cond):.*(?:\bgeom\b|st_intersects)', re.IGNORECASE)
PARAM = re.compile(r'\$[0-9]+\b')
GEOMETRY = re.compile(r"'[0-9a-f]{32,}'::geometry", re.IGNORECASE)


def decision(plan):
    predicates = [line.strip() for line in plan.splitlines() if SPATIAL.search(line)]
    has_params = any(PARAM.search(line) for line in predicates)
    has_literals = any(GEOMETRY.search(line) for line in predicates)
    return {"plan_binding": ("generic" if has_params and not has_literals else
                             "custom" if has_literals and not has_params else "undetermined"),
            "spatial_predicates": predicates}


def measure(state, output):
    path = state / "honua"
    handoff = json.loads((path / "handoff.json").read_text())
    request, = [entry for entry in json.loads((path / "oracle.json").read_text())["requests"] if entry["id"] == "bbox-medium"]
    db = handoff["ids"]["postgis-honua"]
    psql = ["docker", "exec", db, "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "geobench", "-d", "geobench", "-c"]
    addr = urlsplit(handoff["base"])
    url = urlsplit(request["url"])
    expected = [r["id"] for r in request["expected"]["features"]]
    connection = http.client.HTTPConnection(addr.hostname, addr.port, timeout=30)

    def fetch():
        connection.request("GET", f"{url.path}?{url.query}", headers={"Accept": "application/geo+json",
                                                                     "Accept-Encoding": "identity"})
        response = connection.getresponse()
        payload = json.loads(response.read())
        ids = [int(str(feature["id"]).rsplit(".", 1)[-1]) for feature in payload["features"]]
        if response.status != 200 or payload["numberMatched"] != 7603 or payload["numberReturned"] != 100 or ids != expected:
            raise ValueError("Incorrect ordered medium response")

    def sql(query):
        return subprocess.check_output([*psql, query], text=True).strip()

    settings = {"auto_explain.log_min_duration": "0", "auto_explain.log_analyze": "on",
                "auto_explain.log_buffers": "on", "log_min_duration_statement": "0"}
    previous = {name: sql(f"SHOW {name}") for name in settings}
    try:
        for _ in range(24):
            fetch()
        for name, value in settings.items():
            sql(f"ALTER SYSTEM SET {name}='{value}'")
        sql("SELECT pg_reload_conf()")
        time.sleep(.25)
        start = datetime.now(UTC).isoformat()
        time.sleep(.25)
        fetch()
        time.sleep(.25)
        end = datetime.now(UTC).isoformat()
        trace = subprocess.check_output(["docker", "logs", "--since", start, "--until", end, db],
                                        text=True, stderr=subprocess.STDOUT)
    finally:
        connection.close()
        for name, value in previous.items():
            if not re.fullmatch(r"[-0-9a-z]+", value):
                raise ValueError(f"Unexpected setting for {name}")
            sql(f"ALTER SYSTEM SET {name}='{value}'")
        sql("SELECT pg_reload_conf()")
    verified = validate_source_trace(trace)
    executions = {}
    for record in re.split(r"(?m)(?=^\d{4}-\d\d-\d\d )", trace):
        header = HEADER.match(record)
        if not header:
            continue
        for pid, statement in executed_records(record):
            if relations(query_tokens(statement)) != {("public", "bench_points")}:
                continue
            kind = "count" if re.search(r"\bCOUNT\(\*\)", statement, re.IGNORECASE) else "page"
            name = re.search(r"\bexecute ([^:]+):", record.splitlines()[0])
            executions[kind] = {"backend_pid": int(pid), "statement": name[1] if name else "simple"}
    source = {}
    for plan in explained_plans(trace):
        if not SOURCE_SCAN.search(plan):
            continue
        kind = "count" if re.search(r"\bCOUNT\(\*\)", plan, re.IGNORECASE) else "page"
        if kind in source:
            raise ValueError("Repeated source SQL within a single HTTP request")
        source[kind] = decision(plan) | executions[kind] | {"plan": plan}
    if (set(source) != {"page", "count"} or verified["feature_queries"] != 1 or verified["source_count_queries"] != 1):
        raise ValueError("Expected one executed source page and one executed exact count")
    report = {"arm": "parent", "plan_cache_mode": sql("SHOW plan_cache_mode"), "warm_requests": 24,
              "captured_requests": 1, "returned": 100, "matched": 7603, "start_utc": start, "end_utc": end,
              "source_evidence": verified, "plans": source}
    output.write_text(json.dumps(report, indent=2) + "\n")
    print({kind: evidence["plan_binding"] for kind, evidence in source.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    measure(args.state, args.output)
