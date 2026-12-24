"""Shared track support and release-workflow input validation."""

import json
import os
import re
import sys
from pathlib import Path

CORE_TRACKS = ("attribute-filter", "spatial-bbox", "concurrent")
COMMON_TRACKS = {*CORE_TRACKS, "pagination", "wfs-getfeature", "wms-getmap",
                 "wms-reprojection", "wms-getfeatureinfo"}
FILTERED_TRACKS = {"wfs-filtered", "wms-filtered"}
DUAL_SERVER_TRACKS = {"wmts", "wcs", "mvt-tiles", "cog-export"}
RASTER_TRACKS = {"wcs", "cog-export"}
GSR_TRACKS = {"geoservices-export", "geoservices-query", "geoservices-query-diagnostics", "geoservices-identify", "geoservices-pbf"}
HONUA_ONLY_TRACKS = {"mixed-read-write", "rbac-rls"}
KNOWN_TRACKS = COMMON_TRACKS | FILTERED_TRACKS | DUAL_SERVER_TRACKS | GSR_TRACKS | HONUA_ONLY_TRACKS


def supports_test(server, test, geoserver_gsr=False):
    if server not in {"honua", "geoserver", "qgis"} or test not in KNOWN_TRACKS:
        raise ValueError(f"Unknown server/test pair: {server}/{test}")
    if test in COMMON_TRACKS:
        return True
    if test in FILTERED_TRACKS or test in DUAL_SERVER_TRACKS:
        return server in {"honua", "geoserver"}
    if test in GSR_TRACKS:
        return server == "honua" or (server == "geoserver" and geoserver_gsr)
    return server == "honua"  # HONUA_ONLY_TRACKS


def unsupported_reason(server, test, geoserver_gsr=False):
    """Return why the harness does not run a track on a server, or None if it does."""
    if supports_test(server, test, geoserver_gsr):
        return None
    if server == "geoserver" and test in GSR_TRACKS:
        return "GeoServer runs without its GSR extension in this configuration"
    return f"the harness has no {test} request for {server}"


# Display order for a mismatch. Each tile track declares one tier per server.
# A server that sends no cache header can only be declared no_hit_observed.
NO_HIT_OBSERVED = "no_hit_observed"
TILE_CACHE_TIERS = {"warm_tile_cache": "warmed tile cache", "render_per_request": "render per request",
                    NO_HIT_OBSERVED: "no cache hit observed"}

# Honua can answer an unfiltered exact total from a value kept on the database
# session. Runs with that setting on are a cache-assisted product track.
CACHE_ASSISTED = "cache_assisted"
UNVERIFIED = "unverified"
NOT_APPLICABLE = "not_applicable"
# These tracks read tiles or rasters. None of their requests asks for a table total.
NO_TOTAL_TRACKS = {"wmts", "mvt-tiles", "wcs", "cog-export"}
REMEMBERED_TOTALS_REASON = ("Honua may answer unfiltered exact totals from a value remembered on the database session "
                            "(Database__ReuseTableTotals=true)")

# GeoServer counts the matches for every page. A run in which Honua leaves the
# total out is a diagnostic configuration, whatever else it has in common. Its two
# count settings govern the OGC API Features and WFS tracks, not the GeoServices ones.
OMITTED_TOTALS = "omitted_totals"
PAGE_TRACKS = {*CORE_TRACKS, "pagination", "wfs-getfeature", "wfs-filtered", *HONUA_ONLY_TRACKS}


def tile_cache_tiers(test):
    """Return the declared cache tier of each server, or None outside the tile tracks."""
    path = Path(__file__).resolve().parents[1] / "config/full-suite.json"
    return json.loads(path.read_text(encoding="utf-8"))["benchmark"]["native_tile_delivery"].get(test)


def cache_tier_mismatch(tiers):
    """Explain why declared tiers cannot be compared, or return None when they match."""
    used = set((tiers or {}).values())
    if not used <= TILE_CACHE_TIERS.keys():
        raise ValueError(f"Unknown tile cache tier: {sorted(used - TILE_CACHE_TIERS.keys())}")
    if len(used) < 2 or NO_HIT_OBSERVED in used:
        # The absence of a hit signal does not establish a different tier.
        return None
    return "cache tier mismatch: " + " vs ".join(label for tier, label in TILE_CACHE_TIERS.items() if tier in used)


def cache_assistance(run_metadata, test):
    """Return the tier and reason that keep a Honua lead from being a win, or None.

    The tier comes from the replayed container receipt and probe, never from the
    setting that the run requested. Without them, nothing shows a baseline row.
    """
    if test in NO_TOTAL_TRACKS:
        return None
    entry = (run_metadata.get("tests") or {}).get(test) or {}
    verified = run_metadata.get("verified_table_total_reuse") or {}
    if entry.get("cache_tier") == CACHE_ASSISTED:
        return CACHE_ASSISTED, entry.get("cache_tier_reason") or REMEMBERED_TOTALS_REASON
    if verified.get("tier") == "baseline":
        return None
    return (verified.get("tier") or UNVERIFIED,
            verified.get("reason") or "The report holds no evidence that Honua counted the table for each request")


def omitted_totals(verified):
    """Why Honua did less work per page than GeoServer, or None when it counted every page."""
    policies = (verified or {}).get("count_policies")
    if not policies:
        return "The report does not record whether Honua counted the matches for each page"
    if omitting := [f"{name}={value}" for name, value in sorted(policies.items()) if value != "Exact"]:
        return f"Honua left out page totals that GeoServer counts for every page ({', '.join(omitting)})"
    return None


def honua_lead_limit(run_metadata, test):
    """Return the tier and reason that make every Honua lead and tie of a track diagnostic, or None."""
    if limit := cache_assistance(run_metadata, test):
        return limit
    if test in PAGE_TRACKS and (reason := omitted_totals(run_metadata.get("verified_table_total_reuse"))):
        return OMITTED_TOTALS, reason
    return None


def resolve_workflow_image(env):
    servers = env.get("SERVERS", "honua").split()
    tests = env.get("TESTS", " ".join(CORE_TRACKS)).split()
    if env.get("EVIDENCE_ONLY", "false").lower() != "true" and (
        servers != ["honua"] or len(tests) != len(CORE_TRACKS) or set(tests) != set(CORE_TRACKS)
    ):
        raise ValueError("Custom servers/tracks require evidence_only=true; release gates use Honua core tracks.")

    gsr = env.get("GEOSERVER_GSR_ENABLED", "0") == "1"
    supported_pairs = [supports_test(server, test, gsr) for server in servers for test in tests]
    if not any(supported_pairs):
        raise ValueError("No supported server/test pairs selected.")
    image = env.get("GEOSERVER_IMAGE", "").strip() or (
        "docker.osgeo.org/geoserver:3.0.x" if gsr else "docker.osgeo.org/geoserver:3.0.1"
    )
    if "\n" in image or "\r" in image:
        raise ValueError("GeoServer image must be a single Docker image reference.")
    if gsr and not re.search(r":3\.0\.x(?:@sha256:[0-9a-f]{64})?$", image):
        raise ValueError("GSR requires a matching :3.0.x image, optionally pinned as :3.0.x@sha256:<digest>.")
    return image


def main():
    try:
        if sys.argv[1] == "supports":
            return 0 if supports_test(sys.argv[2], sys.argv[3], sys.argv[4] == "1") else 1
        image = resolve_workflow_image(os.environ)
        with Path(os.environ["GITHUB_ENV"]).open("a") as output:
            output.write(f"GEOSERVER_IMAGE={image}\n")
            output.write(f"HONUA_SELECTED={'true' if 'honua' in os.environ.get('SERVERS', 'honua').split() else 'false'}\n")
        print(f"Validated campaign; GeoServer image: {image}")
        return 0
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
