"""Set and attest GeoServer's stock production logging outside timed requests."""

import argparse
import base64
import hashlib
import http.client
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit

# GeoServer 3.0.3, b7a3cd39a0, src/main/src/main/resources/PRODUCTION_LOGGING.xml.
LEVEL = "PRODUCTION_LOGGING.xml"
PROFILE = "geoserver-production-v1"
PROFILE_SHA256 = "d3ab7d61a32dad96d7b597f9cb33af9ec60f1028ec196c5eb85ee6c57d0f791e"
MAX_RESPONSE = 65_536


def expected_logging():
    return {"profile": PROFILE, "level": LEVEL, "stdOutLogging": True, "sha256": PROFILE_SHA256}


def _check_control(key, value):
    # Log4j accepts both dot-separated JVM properties and uppercase environment names.
    name = key.lower().replace(".", "").replace("_", "")
    if ((name == "relinquishlog4jcontrol" and value.strip().lower() == "true")
            or name in ("log4jconfiguration", "log4j2configuration", "log4jconfigurationfile",
                        "log4j2configurationfile", "log4jconfigurationfactory", "log4j2configurationfactory")):
        raise ValueError("GeoServer logging override conflicts with the stock profile")


def _check_java_options(options):
    if not isinstance(options, str) or "\0" in options:
        raise ValueError("invalid GeoServer logging options")
    for option in options.replace('"', "").replace("'", "").split():
        if option.startswith("-D"):
            key, _, value = option[2:].partition("=")
            _check_control(key, value)


def require_geoserver_logging_env(entries):
    """Check the actual container's logging controls without saving any environment values."""
    if not isinstance(entries, (list, tuple)) or not all(isinstance(item, str) for item in entries):
        raise ValueError("invalid GeoServer logging environment")
    for entry in entries:
        name, _, value = entry.partition("=")
        if name in ("EXTRA_JAVA_OPTS", "JAVA_OPTS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS",
                    "_JAVA_OPTIONS", "CATALINA_OPTS"):
            _check_java_options(value)
        else:
            _check_control(name, value)


def require_geoserver_logging(receipt, *, extra_java_opts=""):
    if not isinstance(receipt, dict) or receipt != expected_logging() or receipt["stdOutLogging"] is not True:
        raise ValueError("missing or incorrect GeoServer production logging evidence")
    _check_java_options(extra_java_opts)


def verified_geoserver_logging(directory, metadata):
    """Require the declared production profile and both live readbacks for a completed arm."""
    from evidence_json import unique_json

    tuning = metadata.get("server_tuning")
    geoserver = tuning.get("geoserver") if isinstance(tuning, dict) else None
    if not isinstance(geoserver, dict) or geoserver.get("logging_profile") != PROFILE:
        raise ValueError("missing or incorrect GeoServer logging profile")
    for stage in ("before", "after"):
        path = directory / f"geoserver-logging-{stage}.json"
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"missing GeoServer logging evidence {stage} measurement")
        receipt = unique_json(path.read_text(encoding="utf-8"), path.name)
        require_geoserver_logging(receipt, extra_java_opts=geoserver.get("extra_java_opts", ""))
    return receipt


def geoserver_logging(base, password, *, user="admin", configure=False):
    """Read live settings and profile bytes. Only adapter setup may change the level."""
    origin = urlsplit(base)
    if (origin.scheme not in ("http", "https") or not origin.hostname or origin.username is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        raise ValueError("expected a GeoServer HTTP(S) origin for logging verification")
    connection = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")

    def request(path, body=None):
        # Do not follow redirects with administrator credentials or echo raw server errors.
        headers = {"Authorization": "Basic " + token}
        if body is not None:
            headers["Content-Type"] = "application/xml"
        client = connection(origin.hostname, origin.port, timeout=15)
        try:
            client.request("GET" if body is None else "PUT", "/geoserver/rest/" + path, body, headers)
            with client.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f"GeoServer logging request {path} failed (HTTP {response.status})")
                length = response.length
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE or (length is not None and length != len(data)):
                    raise ValueError(f"oversized or incomplete GeoServer logging response for {path}")
                return data
        except (OSError, http.client.HTTPException):
            raise ValueError(f"GeoServer logging request {path} failed") from None
        finally:
            client.close()

    def verify_stock_profile():
        digest = hashlib.sha256(request("resource/logs/" + LEVEL)).hexdigest()
        if digest != PROFILE_SHA256:
            raise ValueError(f"GeoServer logging profile {LEVEL} differs from stock (SHA-256 {digest})")
        return digest

    if configure:
        # Never activate unverified Log4j configuration, even transiently.
        verify_stock_profile()
        request("logging", (f"<logging><level>{LEVEL}</level>"
                            "<stdOutLogging>true</stdOutLogging></logging>").encode())

    try:
        active = ET.fromstring(request("logging.xml"))
    except ET.ParseError:
        raise ValueError("malformed GeoServer logging settings") from None
    for field, expected in (("level", LEVEL), ("stdOutLogging", "true")):
        nodes = active.findall(field)
        if active.tag != "logging" or len(nodes) != 1 or len(nodes[0]) or nodes[0].text != expected:
            raise ValueError(f"GeoServer logging requires {field}={expected}")
    return {"profile": PROFILE, "level": active.findtext("level"),
            "stdOutLogging": True, "sha256": verify_stock_profile()}


def credentials():
    return {"user": os.environ.get("GS_USER") or "admin",
            "password": os.environ.get("GS_PASS") or os.environ.get("GEOSERVER_ADMIN_PASSWORD") or "geoserver"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true", help="Apply the stock profile during adapter setup")
    parser.add_argument("--output", type=Path, help="Create a new JSON receipt")
    args = parser.parse_args()
    try:
        receipt = geoserver_logging(os.environ["GS_URL"], **credentials(), configure=args.configure)
        data = json.dumps(receipt, sort_keys=True)
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                print(data, file=output)
        else:
            print(data)
    except (KeyError, OSError, ValueError) as error:
        print(f"GeoServer logging verification failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
