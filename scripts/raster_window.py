"""Count GeoTIFF responses that completed before the constant-VU cutoff."""

COUNTS = ("requests", "errors", "http_failures", "delivered_body_bytes", "delivered_pixels")
DRAIN_COUNTS = ("drained_requests", "drained_errors", "drained_body_bytes", "drained_pixels")


def window_counts(counts, *, separate_drain, vus=None):
    """Preserve total counters for validation and subtract only the recorded drain for rates."""
    has_drain = any(key in counts for key in DRAIN_COUNTS)
    if separate_drain is not has_drain:
        raise ValueError("raster drain evidence differs from the workload")
    if not has_drain:
        return counts  # Legacy evidence cannot distinguish completion times.
    if any(type(counts.get(k)) is not int or counts[k] < 0 for k in COUNTS + DRAIN_COUNTS):
        raise ValueError("incomplete raster drain counters")
    if counts["http_failures"] > counts["errors"]:
        raise ValueError("raster HTTP failures exceed all failures")
    if vus is not None and (type(vus) is not int or vus < 1 or counts["drained_requests"] > vus):
        raise ValueError("raster drain exceeds the number of clients")
    # Each VU runs one synchronous request at a time. No successful response
    # can contribute bytes or pixels to both the load and graceful stop.
    drain = {key: counts[counter] for key, counter in zip(
        ("requests", "errors", "delivered_body_bytes", "delivered_pixels"), DRAIN_COUNTS, strict=True)}
    window = {key: counts[key] - value for key, value in drain.items()}
    delivered = counts["requests"] - counts["errors"]
    for part in (window, drain):
        requests, errors = part["requests"], part["errors"]
        body, pixels = part["delivered_body_bytes"], part["delivered_pixels"]
        valid = requests - errors
        if (not 0 <= errors <= requests or body < valid or pixels < valid
                or (not valid and (body or pixels)) or pixels * delivered != valid * counts["delivered_pixels"]):
            raise ValueError("inconsistent raster drain delivery")
    return window
