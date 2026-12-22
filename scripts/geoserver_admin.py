"""Bounded, non-redirecting GeoServer admin requests for the local benchmark stack."""

import base64
import http.client
import os
from urllib.parse import urlsplit

MAX_RESPONSE = 65_536


def credentials():
    return {"user": os.environ.get("GS_USER") or "admin",
            "password": os.environ.get("GS_PASS") or os.environ.get("GEOSERVER_ADMIN_PASSWORD") or "geoserver"}


def admin_client(base, password, *, user="admin"):
    """Return a GET/PUT function for paths relative to the GeoServer context."""
    origin = urlsplit(base)
    if (origin.scheme not in ("http", "https") or not origin.hostname or origin.username is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        raise ValueError("expected a GeoServer HTTP(S) origin for admin requests")
    connection = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")

    def request(path, body=None):
        # Do not follow redirects with administrator credentials or echo raw server errors.
        headers = {"Authorization": "Basic " + token}
        if body is not None:
            headers["Content-Type"] = "application/xml"
        client = connection(origin.hostname, origin.port, timeout=15)
        try:
            client.request("GET" if body is None else "PUT", "/geoserver/" + path, body, headers)
            with client.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f"GeoServer request {path} failed (HTTP {response.status})")
                length = response.length
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE or (length is not None and length != len(data)):
                    raise ValueError(f"oversized or incomplete GeoServer response for {path}")
                return data
        except (OSError, http.client.HTTPException):
            raise ValueError(f"GeoServer request {path} failed") from None
        finally:
            client.close()

    return request
