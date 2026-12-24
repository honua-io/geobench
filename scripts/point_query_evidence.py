"""Required settings for the standard workloads checked against the 100K-point fixture."""

SMALL = "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276"
POLICIES = {"HONUA_NUMBER_MATCHED_POLICY": "OgcFeatures__NumberMatchedPolicy",
            "HONUA_WFS_NUMBER_MATCHED_POLICY": "Wfs20__NumberMatchedPolicy"}


def query_env(track):
    if track in ("wms-getfeatureinfo", "geoservices-identify"):
        return {"GEOBENCH_POINT_FIXTURE_SHA256": SMALL}
    if track in ("wfs-getfeature", "wfs-filtered"):
        policy = "HONUA_WFS_NUMBER_MATCHED_POLICY"
    elif track in ("attribute-filter", "spatial-bbox", "concurrent", "pagination"):
        policy = "HONUA_NUMBER_MATCHED_POLICY"
    else:
        return {}
    controls = {"GEOBENCH_POINT_FIXTURE_SHA256": SMALL,
                policy: "Exact", "BBOX_TOLERANCE_DEG": "0.0001"}
    if track == "pagination":
        controls.update(PAGINATION_SHALLOW_OFFSET="100", PAGINATION_MEDIUM_OFFSET="10000",
                        PAGINATION_DEEP_OFFSET="90000")
    return controls


def generator_env(track, environment):
    """Record only the validation inputs passed to this k6 process."""
    return {key: environment[key] for key in query_env(track) if key in environment}


def verify_generator(track, receipt):
    expected = query_env(track)
    if expected and receipt.get("point_query_env") != expected:
        raise ValueError(f"{track} generator did not use the pinned point query settings")


def count_policies(environment):
    """Allowlist the two Compose settings. Reject ambiguous .NET configuration keys."""
    keys = {name.lower(): name for name in POLICIES.values()}
    actual = {}
    for item in environment:
        key, sep, value = item.partition("=")
        name = keys.get(key.replace(":", "__").lower())
        if name:
            if not sep or name in actual:
                raise ValueError(f"ambiguous Honua count setting {name}")
            actual[name] = value
    return actual


def table_total_reuse(environment):
    """Return the container's reuse setting, or None when it is absent, ambiguous or unreadable."""
    values = [item.partition("=")[2].lower() for item in environment
              if item.partition("=")[0].replace(":", "__").lower() == "database__reusetabletotals"]
    return {"true": True, "false": False}.get(values[0]) if len(values) == 1 else None


def verify(tests, honua):
    actual = honua.get("count_policies", {})
    for track, entry in tests.items():
        expected = query_env(track)
        if not expected:
            continue
        if entry.get("point_query_env") != expected:
            raise ValueError(f"{track} requires the pinned point query settings")
        for policy, name in POLICIES.items():
            if policy in expected and actual.get(name) != expected[policy]:
                raise ValueError(f"{track} requires exact counts in the Honua runtime ({name})")
