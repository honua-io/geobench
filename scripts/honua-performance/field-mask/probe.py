"""Verify masked responses and count SQL executions on serial OGC requests."""

import csv
import gzip
import hashlib
import http.client
import importlib.util
import json
import math
import os
import re
import statistics
import sys
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

HERE = Path(__file__).resolve().parent
ARMS = ("base1", "candidate1", "candidate2", "base2")
MODES = ("fallback", "matched")
DELAYS = ("local", "delayed")
SAMPLE_REQUESTS = 41
SPEC = importlib.util.spec_from_file_location("metadata_probe", HERE.parent / "follow-up/metadata/probe.py")
ORACLE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ORACLE)


def request(conn, path):
    start = time.perf_counter_ns()
    conn.request("GET", path, headers={"Accept-Encoding": "gzip"})
    response = conn.getresponse()
    body = response.read()
    ms = (time.perf_counter_ns() - start) / 1e6
    if response.getheader("Content-Encoding") == "gzip":
        body = gzip.decompress(body)
    return response.status, json.loads(body), ms


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def stable_page(data):
    assert data["timeStamp"]
    page = {key: value for key, value in data.items() if key != "timeStamp"}
    # The served host and port are caller-selected. Keep the path, query and fragment.
    links = []
    for link in data["links"]:
        url = urlsplit(link["href"])
        links.append({**link, "href": urlunsplit(("", "", url.path, url.query, url.fragment))})
    return digest({**page, "links": links})


def measure(stage, raw, label):
    if not __debug__:
        raise ValueError("Response checks require Python assertions")
    mode = label.split("-")[-1]
    hidden, visible = ("temperature", "population") if mode == "matched" else ("population", "temperature")
    path, rows, size = ORACLE.load_cases(raw)["equality"]
    conn = http.client.HTTPConnection("localhost", int(os.environ["HONUA_PORT"]), timeout=30)
    samples = []
    hashes = set()
    try:
        if stage == "warm":
            invalid = path.split("?")[0] + "?" + urlencode({"f": "json", "limit": 1, "properties": hidden})
            status, _, _ = request(conn, invalid)
            assert status == HTTPStatus.BAD_REQUEST, (label, hidden, status)
            allowed = path.split("?")[0] + "?" + urlencode({"f": "json", "limit": 1, "properties": visible})
            status, data, _ = request(conn, allowed)
            assert status == HTTPStatus.OK, (label, visible, status)
            assert len(data["features"]) == 1 and set(data["features"][0]["properties"]) == {visible}, label
        for _ in range(10 if stage == "warm" else SAMPLE_REQUESTS):
            status, data, ms = request(conn, path)
            assert status == HTTPStatus.OK, (label, status, data)
            ORACLE.check_page(data, rows, size)
            for feature in data["features"]:
                props = feature["properties"]
                assert hidden not in props and visible in props, (label, hidden, visible, list(props))
            hashes.add(stable_page(data))
            samples.append(ms)
    finally:
        conn.close()
    assert len(hashes) == 1
    if stage == "sample":
        (raw / f"{label}.json").write_text(json.dumps({"ms": samples, "sha256": hashes.pop()}))


def mask_sql(path):
    counts = {"role": 0, "layer": 0, "scoped": 0}
    rows = counts.copy()
    with path.open() as source:
        for row in csv.DictReader(source):
            sql = " ".join(row["query"].replace('"', "").lower().split())
            if "from honua.rbac_field_mask_policies " not in sql:
                continue
            if sql.startswith("select policy_id,"):
                group = "role" if " and (role = " in sql else "layer"
            elif sql.startswith("select attribute collate ") and "bool_or(" in sql:
                group = "scoped"
            else:
                raise ValueError(f"Unclassified mask SQL in {path.name}")
            counts[group] += int(row["calls"])
            rows[group] += int(row["rows"])
    return counts, rows


def latency(samples):
    return {"p50_ms": round(statistics.median(samples), 3),
            "p95_ms": round(statistics.quantiles(samples, n=100, method="inclusive")[94], 3)}


def read_ping(raw, arm, delay):
    ping = (raw / f"{arm}-{delay}.ping").read_text()
    avg = re.search(r"(?:rtt|round-trip) min/avg/max/[^=]+ = [\d.]+/([\d.]+)/", ping)
    if not avg:
        raise ValueError(f"Missing ping RTT for {arm} {delay}")
    return float(avg[1])


def summary(raw):
    windows = {}
    aggregate = {}
    pages = {mode: set() for mode in MODES}
    for delay in DELAYS:
        for mode in MODES:
            fingerprints = set()
            series = {"base": [], "candidate": []}
            for arm in ARMS:
                label = f"{arm}-{delay}-{mode}"
                data = json.loads((raw / f"{label}.json").read_text())
                arm_type = arm[:-1]
                fingerprints.add(data["sha256"])
                if len(data["ms"]) != SAMPLE_REQUESTS or not all(math.isfinite(ms) and ms > 0 for ms in data["ms"]):
                    raise ValueError(f"Invalid 41-request timing window for {label}")
                measured = data["ms"][1:]
                series[arm_type].extend(measured)
                n = len(data["ms"])
                expected = {"role": n, "layer": n * (1 + int(mode == "fallback")), "scoped": 0}
                if arm_type == "candidate":
                    expected = {"role": 0, "layer": n, "scoped": n}
                counts, rows = mask_sql(raw / f"{label}.csv")
                if counts != expected:
                    raise ValueError(f"{label}: got {counts}, expected {expected}")
                windows[label] = {"requests": n, "timed": len(measured), **latency(measured),
                                  "mask_sql_calls": counts, "mask_rows_returned": rows}
            if len(fingerprints) != 1:
                raise ValueError(f"Response parity failed for {mode} {delay}")
            pages[mode].update(fingerprints)
            aggregate[f"{delay}-{mode}"] = {"sha256": fingerprints.pop(), **{a: latency(t) for a, t in series.items()}}
    if any(len(hashes) != 1 for hashes in pages.values()):
        raise ValueError("Response parity failed across network conditions")
    rtt = {delay: {arm: read_ping(raw, arm, delay) for arm in ARMS} for delay in DELAYS}
    return {"aggregate": aggregate, "database_ping_mean_ms_by_process": rtt, "windows": windows}


if __name__ == "__main__":
    if sys.argv[1] == "summarize":
        print(json.dumps(summary(Path(sys.argv[2])), indent=2))
    else:
        measure(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
