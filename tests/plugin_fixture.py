"""Synthetic, sealed GeoServer inventories for replay tests."""

import hashlib
import json


def plugin_receipt(release="3.0.2", *, gsr=False):
    modules = ["gs-main", "gs-ogcapi-features"]
    if gsr or release == "3.0.3":
        modules.append("gs-gsr")
    names = [f"{module}-{release}.jar" for module in [*modules, "gs-ogcapi-core"]]
    names.append("library.jar")
    if release == "3.0.3":
        names.extend(f"dependency-{i}.jar" for i in range(320 - len(names)))
    jars = [hashlib.sha256(name.encode()).hexdigest() + "  /usr/local/tomcat/webapps/geoserver/WEB-INF/lib/" + name
            for name in names]
    return {"versions": dict.fromkeys(modules, release), "sha256": jars}


def seal_logging(directory, attempt):
    from geoserver_logging import expected_logging

    for when in ("before", "after"):
        key = f"{attempt['id']}/geoserver-logging-{when}.json"
        path = directory / key
        path.write_text(json.dumps(expected_logging()) + "\n")
        attempt.setdefault("artifact_sha256", {})[key] = hashlib.sha256(path.read_bytes()).hexdigest()


def seal_plugins(directory, attempt, receipt):
    seal_logging(directory, attempt)
    relative = f"{attempt['id']}/plugins.json"
    path = directory / relative
    path.write_text(json.dumps(receipt) + "\n")
    attempt.setdefault("artifact_sha256", {})[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return path
