"""Recognize paired evidence that the GeoServer gsr module ignores page and order parameters."""

PARAMETERS = "resultRecordCount/resultOffset/orderByFields"
ORDER_PROBE = "ordering-desc"


def reason(version):
    return f"GeoServer {version} gsr ignores {PARAMETERS}"


def ignored_parameter(request, row, answer, default_limit):
    """Classify one failed GeoServer check against the database answer.

    k6 only reports a wrong count or ID sequence for an HTTP 200 feature page.
    This is half of the evidence. The other server must also pass the same request.
    """
    limit = request.get("limit", default_limit)
    matched, returned = answer.get("matched"), row.get("returned")
    if type(matched) is not int or type(returned) is not int:
        return None
    if row["failure"] == "wrong feature count" and limit < returned <= matched:
        return "resultRecordCount"
    if row["failure"] != "wrong ID sequence" or matched > limit:
        return None
    observed = row.get("returnedIds")
    if not isinstance(observed, list) or any(type(i) is not int for i in observed):
        return None
    # The generator repeats the full attribute and geometry check without the order.
    if row.get("failureIgnoringOrder", "not checked") is not None:
        return None
    expected = [feature["id"] for feature in answer["features"]]
    if observed != expected and sorted(observed) == sorted(expected):
        return "orderByFields"
    return None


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
