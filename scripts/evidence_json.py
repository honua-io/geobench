"""One interpretation of each JSON document used by the full-suite reviewer."""

import json
import math


def unique_json(text, label):
    """Reject duplicate keys at every level and values JSON cannot represent."""
    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f"duplicate {label} key {key!r}")
            fields[key] = value
        return fields

    def finite_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError(f"non-finite {label} number")
        return value

    return json.loads(text, object_pairs_hook=unique_fields, parse_constant=finite_float, parse_float=finite_float)
