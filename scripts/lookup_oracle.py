"""Decide which fixture features a WMS lookup in the raster corpus may and must return.

Both servers search three pixels around the centre of the requested pixel. Each one rounds
the position and the edge of the search its own way, so features within two pixels are
required and features more than four pixels away are wrong.
"""

TOLERANCE_PIXELS = 3
ROUNDING_PIXELS = 1


def ids_within(request, points, radius):
    """Return the numbers of the (number, longitude, latitude) points in the square around the lookup."""
    west, south, east, north = request["bbox"]
    size = request.get("width", 256)
    pixel_width, pixel_height = (east - west) / size, (north - south) / size
    x = west + (request["i"] + 0.5) * pixel_width
    y = north - (request["j"] + 0.5) * pixel_height
    return sorted(number for number, lon, lat in points
                  if abs(lon - x) <= radius * pixel_width and abs(lat - y) <= radius * pixel_height)


def expected_features(request, points):
    return {"required_ids": ids_within(request, points, TOLERANCE_PIXELS - ROUNDING_PIXELS),
            "allowed_ids": ids_within(request, points, TOLERANCE_PIXELS + ROUNDING_PIXELS)}


def lookup_problem(ids, request):
    """Return why these feature numbers are a wrong answer, or None."""
    limit = request["feature_count"]
    if not isinstance(ids, list) or any(type(number) is not int for number in ids):
        return "has no record of the returned features"
    if len(set(ids)) != len(ids) or len(ids) > limit:
        return "returned repeated or too many features"
    if not set(ids) <= set(request["allowed_ids"]):
        return "returned a feature outside the lookup position"
    if len(ids) < limit and not set(request["required_ids"]) <= set(ids):
        return "missed a feature at the lookup position"
    return None
