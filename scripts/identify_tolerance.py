"""Find out before timing whether a server honours the search tolerance of an identify request.

Every timed identify request searches some pixels around its position. A server that ignores
the tolerance cannot answer it, so the track is unsupported there. The probe asks for a position
beside an isolated feature of the pinned fixture. Only an answer that does not change with the
tolerance shows that the server ignores it. Any other wrong answer is left to the timed checks.
"""

import argparse
import json
import re
import sys
import tempfile
import urllib.error
import urllib.request
from os import environ
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from point_query_evidence import SMALL

TRACK = "geoservices-identify"
SERVERS = ("honua", "geoserver")
REPORT_KEY = "measured_unsupported"
# The nearest other feature of the fixture is more than half a degree away.
FEATURE, LONGITUDE, LATITUDE = 64, 15.869506, 42.233604
VIEW_DEGREES, VIEW_PIXELS = 1.0, 256
OFFSET_PIXELS = 1.5
TOLERANCES = (0, 5)
# Each request: name, distance from the feature in pixels, tolerance in pixels.
REQUESTS = (("at feature", 0, TOLERANCES[1]), *((f"tolerance {pixels}", OFFSET_PIXELS, pixels) for pixels in TOLERANCES))
REASON = (f"ignores tolerance: {OFFSET_PIXELS} pixels from an isolated feature, a tolerance of {TOLERANCES[0]} and of "
          f"{TOLERANCES[1]} pixels gave the same answer without that feature")


def receipt_name(server):
    return f"{server}-identify-tolerance.json"


def endpoint(server):
    """Return the identify path and layer of a server."""
    if server == "honua":
        service = environ.get("HONUA_GSR_SERVICE_ID") or environ.get("HONUA_SERVICE_NAME") or "default"
        layer = environ.get("HONUA_GSR_LAYER_ID") or environ.get("HONUA_COLLECTION_ID") or "1"
        return f"/rest/services/{service}/MapServer/identify", layer
    service = environ.get("GEOSERVER_GSR_SERVICE") or "geobench"
    return f"/geoserver/gsr/services/{service}/MapServer/identify", environ.get("GEOSERVER_GSR_LAYER_ID") or "0"


def request_parameters(offset, tolerance):
    """Describe a lookup at the centre of a view, some pixels east of the isolated feature."""
    longitude, half = LONGITUDE + offset * VIEW_DEGREES / VIEW_PIXELS, VIEW_DEGREES / 2
    extent = (longitude - half, LATITUDE - half, longitude + half, LATITUDE + half)
    return {"f": "json", "geometry": f"{longitude:.6f},{LATITUDE:.6f}", "geometryType": "esriGeometryPoint", "sr": "4326",
            "mapExtent": ",".join(f"{edge:.6f}" for edge in extent), "imageDisplay": f"{VIEW_PIXELS},{VIEW_PIXELS},96",
            "tolerance": str(tolerance), "returnGeometry": "true"}


def feature_ids(status, body):
    """Return the fixture numbers in a valid identify answer, or None."""
    try:
        payload = json.loads(body)
        if status != 200 or "error" in payload:
            return None
        names = [re.fullmatch(r"feature_([1-9][0-9]*)", result["attributes"]["feature_name"]) for result in payload["results"]]
        return sorted(int(name[1]) for name in names)
    except (KeyError, TypeError, ValueError):
        return None


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def probe(server, base_url, run_nonce):
    path, layer = endpoint(server)
    answers = []
    for name, offset, tolerance in REQUESTS:
        url = f"{base_url}{path}?{urlencode({**request_parameters(offset, tolerance), 'layers': f'all:{layer}'})}"
        status, body = fetch(url)
        answers.append({"request": name, "url": url, "status": status, "feature_ids": feature_ids(status, body)})
    return {"schema_version": 1, "run_nonce": run_nonce, "server": server, "test": TRACK, "answers": answers}


def _requested(answer, offset, tolerance):
    actual = parse_qs(urlsplit(answer["url"]).query)
    return all(actual.get(key) == [value] for key, value in request_parameters(offset, tolerance).items())


def unsupported_reason(receipt):
    """Return why the answers show that the server ignores the tolerance, or None."""
    answers = receipt["answers"]
    if ([answer["request"] for answer in answers] != [name for name, *_ in REQUESTS]
            or not all(_requested(answer, *request[1:]) for answer, request in zip(answers, REQUESTS, strict=True))):
        raise ValueError(f"{receipt['server']} identify tolerance probe did not send the expected requests")
    at_feature, *beside = (answer["feature_ids"] for answer in answers)
    if at_feature != [FEATURE] or beside[0] is None or beside[0] != beside[1] or FEATURE in beside[0]:
        return None
    return REASON


def needs_probe(metadata, server):
    """Only a run on the pinned fixture has the isolated feature and a check on the answers."""
    entry = metadata.get("tests", {}).get(TRACK) or {}
    enabled = server != "geoserver" or metadata.get("server_tuning", {}).get("geoserver", {}).get("gsr_enabled") is True
    pinned = (entry.get("point_query_env") or {}).get("GEOBENCH_POINT_FIXTURE_SHA256") == SMALL
    return server in SERVERS and server in metadata.get("servers", []) and enabled and pinned


def measured_unsupported(directory, metadata):
    """Return {server: {track: reason}} from the probe receipts of a run. A run without a receipt supports the track."""
    found = {}
    for server in SERVERS:
        path = Path(directory) / receipt_name(server)
        if not needs_probe(metadata, server) or not path.exists():
            continue
        receipt = json.loads(path.read_text())
        if (receipt["server"], receipt["test"]) != (server, TRACK) or receipt["run_nonce"] != metadata.get("run_nonce"):
            raise ValueError(f"{path.name} is not from this run")
        if reason := unsupported_reason(receipt):
            found[server] = {TRACK: reason}
    return found


def unmeasured_lines(run_metadata):
    gaps = run_metadata.get(REPORT_KEY, {})
    if not gaps:
        return []
    return ["## Tracks a Server Does Not Support", "",
            ("A probe before the load showed that these tracks cannot be measured. "
             "The other server's rows have no comparison and are not a lead."), "",
            *(f"- `{server}/{test}`: {reason}" for server, tests in sorted(gaps.items()) for test, reason in tests.items()), ""]


def require_packaged_probe(contents, metadata, reported):
    """Require the measured gaps of a report to follow from the packaged probe receipts, and every claim to have one."""
    with tempfile.TemporaryDirectory() as folder:
        for name in map(receipt_name, SERVERS):
            if name in contents:
                (Path(folder) / name).write_bytes(contents[name])
        if measured_unsupported(folder, metadata) != reported.get(REPORT_KEY, {}):
            raise ValueError("report.json lists unsupported tracks that differ from the packaged identify tolerance probes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "reason"))
    parser.add_argument("--server", required=True)
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--url", help="base URL of the server, for the probe")
    args = parser.parse_args()
    try:
        metadata = json.loads((args.results_dir / "benchmark-metadata.json").read_text())
        if args.action == "probe":
            if needs_probe(metadata, args.server):
                receipt = probe(args.server, args.url, metadata["run_nonce"])
                (args.results_dir / receipt_name(args.server)).write_text(json.dumps(receipt, indent=2) + "\n")
        else:
            print(measured_unsupported(args.results_dir, metadata).get(args.server, {}).get(TRACK, ""))
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"ERROR: identify tolerance probe: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
