"""Decide which map lookup rows measured checked lookups that found something.

A lookup row can only be scored if every correct answer was compared with the pinned fixture and
held a feature. Otherwise a server that finds nothing could lead it.
"""

from error_disclosure import scored_cells
from point_query_evidence import SMALL

LOOKUP_TRACKS = ("wms-getfeatureinfo", "geoservices-identify")
# The harness sets or states the search radius of these servers, so it knows their correct answers.
CHECKED_SERVERS = {"honua", "geoserver"}
SHARE = "empty_answer_share"


def is_pinned(run_metadata, test):
    entry = (run_metadata.get("tests") or {}).get(test) or {}
    return (entry.get("point_query_env") or {}).get("GEOBENCH_POINT_FIXTURE_SHA256") == SMALL


def unchecked_features(run_metadata, test, servers):
    """Return why the features in the answers of a lookup track were not checked, or None."""
    if test not in LOOKUP_TRACKS:
        return None
    if not is_pinned(run_metadata, test):
        return "features not checked: the run did not pin the point fixture"
    if unchecked := sorted(set(servers) - CHECKED_SERVERS):
        return f"features not checked for {', '.join(unchecked)}"
    return None


def unscored_lookup(run_metadata, test, rows):
    """Return why one lookup row is diagnostic, or None. rows maps each compared server to its scores."""
    if test not in LOOKUP_TRACKS:
        return None
    if reason := unchecked_features(run_metadata, test, rows):
        return reason
    shares = {server: row.get(SHARE) for server, row in rows.items()}
    if unknown := sorted(server for server, share in shares.items() if share is None):
        return f"no record of the empty answers of {', '.join(unknown)}"
    if any(shares.values()):
        return "correct answers without a feature: " + describe_shares(shares)
    return None


def describe_shares(shares):
    return ", ".join(f"{server} {'not recorded' if share is None else f'{share:.2%}'}" for server, share in sorted(shares.items()))


def lookup_lines(results, run_metadata):
    """List the share of correct answers without a feature for every scored lookup row."""
    rows = {}
    for server, test, scenario, row in scored_cells(results):
        if test in LOOKUP_TRACKS:
            rows.setdefault((test, scenario), {})[server] = row
    if not rows:
        return []
    lines = ["## Map Lookups", "", "Share of correct answers without a feature. A row other than 0% is diagnostic.", ""]
    for (test, scenario), servers in sorted(rows.items()):
        unchecked = unchecked_features(run_metadata, test, servers)
        shares = describe_shares({server: row.get(SHARE) for server, row in servers.items()})
        lines.append(f"- `{test}/{scenario}`: {shares}" + (f". Diagnostic, {unchecked}" if unchecked else ""))
    return [*lines, ""]


def require_checked_lookups(run_metadata):
    """Refuse to publish a lookup track whose answers were only checked for their structure."""
    if unpinned := [test for test in LOOKUP_TRACKS if test in run_metadata.get("tests", {}) and not is_pinned(run_metadata, test)]:
        raise ValueError(f"features not checked in {', '.join(unpinned)}: set GEOBENCH_POINT_FIXTURE_SHA256 and measure again")
