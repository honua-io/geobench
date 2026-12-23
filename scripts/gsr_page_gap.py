"""Recognize paired evidence that the GeoServer gsr module ignores page and order parameters."""

PARAMETERS = ("resultRecordCount", "resultOffset", "orderByFields")
ORDER_PROBE = "ordering-desc"


def reason(version, parameters):
    return f"GeoServer {version} gsr ignores {'/'.join(parameters)}"


def by_parameters(items, parameters_of):
    """Group items by the exact parameters observed to be ignored, in a fixed order."""
    groups = {}
    for item in items:
        names = parameters_of(item)
        groups.setdefault(tuple(p for p in PARAMETERS if p in names), []).append(item)
    return groups


def ignored_parameters(request, row, answer, default_limit):
    """Name the parameters one failed GeoServer check shows were ignored.

    k6 only reports a wrong count or ID sequence for an HTTP 200 feature page.
    This is half of the evidence. The other server must also pass the same request.
    Paging is ignored only if every matching row came back. Any other oversized
    page (such as 101 rows for a limit of 100) is an ordinary wrong answer.
    """
    limit = request.get("limit", default_limit)
    matched, returned = answer.get("matched"), row.get("returned")
    if type(matched) is not int or type(returned) is not int:
        return ()
    if row["failure"] == "wrong feature count" and returned == matched:
        return (("resultRecordCount",) if matched > limit else ()) + (("resultOffset",) if request.get("offset", 0) else ())
    if row["failure"] != "wrong ID sequence" or matched > limit:
        return ()
    observed = row.get("returnedIds")
    if not isinstance(observed, list) or any(type(i) is not int for i in observed):
        return ()
    # The generator repeats the full attribute and geometry check without the order.
    if row.get("failureIgnoringOrder", "not checked") is not None:
        return ()
    expected = [feature["id"] for feature in answer["features"]]
    if observed != expected and sorted(observed) == sorted(expected):
        return ("orderByFields",)
    return ()


def split_scenarios(scenarios, mixed, unsupported, invalid):
    """Separate invalid, unsupported and unaffected scenarios from request verdicts.

    Any other failure takes precedence in a mix. A failed ordering probe still
    invalidates every scenario unless the probe itself has paired gap evidence.
    """
    groups = {"invalid": [], "unsupported": [], "unaffected": []}
    for scenario in scenarios:
        requests = set(mixed) if scenario.startswith("mixed:") else {scenario}
        if ORDER_PROBE in invalid or requests & invalid:
            groups["invalid"].append(scenario)
        elif requests & unsupported:
            groups["unsupported"].append(scenario)
        else:
            groups["unaffected"].append(scenario)
    return groups
