"""Decide which fixture features a WMS lookup in the raster corpus may and must return.

Both servers search three pixels around the centre of the requested pixel. Each one rounds
the position and the edge of the search its own way, and a search may be a circle or a square.
Features within a circle of two pixels are required. Features outside a square of four pixels
to each side are wrong.
"""

from math import hypot

TOLERANCE_PIXELS = 3
ROUNDING_PIXELS = 1


def expected_features(request, points):
    """Return the numbers of the (number, longitude, latitude) points that a lookup must and may return."""
    west, south, east, north = request["bbox"]
    size = request.get("width", 256)
    pixel_width, pixel_height = (east - west) / size, (north - south) / size
    x = west + (request["i"] + 0.5) * pixel_width
    y = north - (request["j"] + 0.5) * pixel_height
    distances = [(number, abs(lon - x) / pixel_width, abs(lat - y) / pixel_height) for number, lon, lat in points]
    inner, outer = TOLERANCE_PIXELS - ROUNDING_PIXELS, TOLERANCE_PIXELS + ROUNDING_PIXELS
    return {"required_ids": sorted(number for number, *offset in distances if hypot(*offset) <= inner),
            "allowed_ids": sorted(number for number, *offset in distances if max(offset) <= outer)}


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
