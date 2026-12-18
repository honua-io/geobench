"""Verify the installed GeoServer libraries shared by controls and measurements."""

import hashlib
import re

from feature_contract import validate_plugin_jars

GEOSERVER_RELEASES = {
    "ogc": {"3.0.2", "3.0.3"},
    "wms": {"3.0.2", "3.0.3"},
    "gsr": {"3.0.3-SNAPSHOT", "3.0.3"},
}
# Complete sha256sum manifest of the pinned 3.0.3 image, including extensions.
GEOSERVER_303_JAR_COUNT = 320
GEOSERVER_303_JAR_MANIFEST_SHA256 = "f8d0efc2083004a9c2b88d872ef2fbb82dfe99ff4ec9b819b28ab3c5235cc230"
JAR_LINE = re.compile(r"[0-9a-f]{64}  /usr/local/tomcat/webapps/geoserver/WEB-INF/lib/([^/\\\s\x00]+\.jar)")


def plugin_inventory(jars, protocol):
    """Return versions and a comparable inventory independent of find order."""
    if not isinstance(jars, list) or not jars:
        raise ValueError("Missing GeoServer JAR inventory")
    names = set()
    for line in jars:
        match = isinstance(line, str) and JAR_LINE.fullmatch(line)
        if not match or match[1] in names:
            raise ValueError("Invalid or duplicate GeoServer JAR path")
        names.add(match[1])
    versions = validate_plugin_jars(jars, protocol == "gsr")
    release = versions["gs-main"]
    if release not in GEOSERVER_RELEASES[protocol] or any(value != release for value in versions.values()):
        raise ValueError("Unexpected GeoServer release")
    if any(not name.endswith(f"-{release}.jar") for name in names if name.startswith("gs-")):
        raise ValueError("Unexpected GeoServer module release")
    inventory = tuple(sorted(jars))
    if release == "3.0.3":
        manifest = ("\n".join(inventory) + "\n").encode("utf-8")
        if (len(inventory) != GEOSERVER_303_JAR_COUNT
                or hashlib.sha256(manifest).hexdigest() != GEOSERVER_303_JAR_MANIFEST_SHA256):
            raise ValueError("GeoServer 3.0.3 JAR manifest differs from pinned image")
    return versions, inventory
