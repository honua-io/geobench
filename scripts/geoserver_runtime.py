"""Capture the deployed GeoServer libraries and verify the pinned release recipe."""

import subprocess

from geoserver_plugins import GEOSERVER_303_JAR_MANIFEST_SHA256, plugin_inventory

MANIFEST = "/opt/geobench-jars.sha256"
RECIPE = "geobench-geoserver:release-3.0.3"
LIB = "/usr/local/tomcat/webapps/geoserver/WEB-INF/lib"


def release_inventory(jars, image, *, declared=False):
    """Keep older raster receipts replayable without reclassifying them as the release."""
    if declared or image == RECIPE or (isinstance(jars, list) and any(
        isinstance(line, str) and line.endswith("/gs-gsr-3.0.3.jar") for line in jars
    )):
        versions, inventory = plugin_inventory(jars, "gsr")
        if versions["gs-main"] != "3.0.3":
            raise ValueError("GeoServer version differs from the pinned release")
        return list(inventory)
    return None


def runtime_jars(container, image, *, pinned_only=False):
    """Read the built-in manifest and independently hash the live classpath after startup."""
    output = subprocess.check_output([
        "docker", "exec", container, "sh", "-ec",
        (f"if [ -f {MANIFEST} ]; then sha256sum {MANIFEST}; else echo absent; fi\n"
         f"find {LIB} -name '*.jar' -exec sha256sum {{}} +"),
    ], text=True)
    marker, *jars = output.splitlines()
    declared = marker != "absent"
    if declared and marker != f"{GEOSERVER_303_JAR_MANIFEST_SHA256}  {MANIFEST}":
        raise ValueError("GeoServer image JAR manifest changed")
    inventory = release_inventory(jars, image, declared=declared)
    if inventory is not None and not declared:
        raise ValueError("Missing pinned GeoServer image JAR manifest")
    return inventory if pinned_only else sorted(jars)
