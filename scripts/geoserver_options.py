"""Give GeoServer the three-pixel lookup radius that the harness checks its map lookups against.

The options only affect GetFeatureInfo. Every GeoServer container of a campaign gets them, so
that all its tracks and its calibration run on the same deployment.
"""

import os
import sys

from feature_contract import GEOSERVER_EXTRA_JAVA_OPTS

LOOKUP_OPTIONS = {"org.geoserver.wms.featureinfo.render.enabled": "false", "org.geoserver.wms.featureinfo.minBuffer": "3"}


def _lookup_values(java_options):
    """Return every value given to each lookup option. The JVM uses the last one."""
    values = {name: [] for name in LOOKUP_OPTIONS}
    for option in java_options.replace('"', "").replace("'", "").split():
        name, _, value = option.removeprefix("-D").partition("=")
        if option.startswith("-D") and name in values:
            values[name].append(value)
    return values


def with_lookup_options(java_options):
    """Append the lookup options that are absent. Refuse any other value, wherever it stands."""
    options = [java_options]
    for name, values in _lookup_values(java_options).items():
        expected = LOOKUP_OPTIONS[name]
        if set(values) - {expected}:
            raise ValueError(f"GeoServer lookups require -D{name}={expected}, not {', '.join(values)}")
        if not values:
            options.append(f"-D{name}={expected}")
    return " ".join(options)


def has_lookup_options(java_options):
    return all(set(values) == {LOOKUP_OPTIONS[name]} for name, values in _lookup_values(java_options).items())


if __name__ == "__main__":
    try:
        print(with_lookup_options(os.environ.get("GEOSERVER_EXTRA_JAVA_OPTS") or GEOSERVER_EXTRA_JAVA_OPTS))
    except ValueError as error:
        sys.exit(f"ERROR: {error}")
