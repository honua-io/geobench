"""Configure and verify the point layer's GeoWebCache flag during adapter setup."""

import argparse
import os
import sys
import xml.etree.ElementTree as ET

from geoserver_admin import admin_client, credentials

LAYER = "geobench:bench_points"
PATH = f"gwc/rest/layers/{LAYER}.xml"


def read_layer(request):
    data = request(PATH)
    if b"<!DOCTYPE" in data:
        raise ValueError("unexpected GeoWebCache document type")
    try:
        layer = ET.fromstring(data)
    except ET.ParseError:
        raise ValueError("malformed GeoWebCache layer") from None
    if layer.tag != "GeoServerLayer":
        raise ValueError("expected a GeoServerLayer")
    for field, allowed in (("name", (LAYER,)), ("enabled", ("true", "false"))):
        nodes = layer.findall(field)
        if len(nodes) != 1 or len(nodes[0]) or nodes[0].text not in allowed:
            raise ValueError(f"invalid GeoWebCache layer {field}")
    return layer


def configure(request, *, enabled):
    expected = "true" if enabled else "false"
    layer = read_layer(request)
    if layer.findtext("enabled") == expected:
        return
    # GWC accepts a complete layer replacement. A partial JSON PUT fails on 3.0.3.
    layer.find("enabled").text = expected
    request(PATH, ET.tostring(layer, encoding="utf-8", xml_declaration=True))
    if read_layer(request).findtext("enabled") != expected:
        raise ValueError(f"expected GeoWebCache enabled={expected} for {LAYER}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("enabled", choices=("0", "1"))
    enabled = parser.parse_args().enabled == "1"
    try:
        configure(admin_client(os.environ["GS_URL"], **credentials()), enabled=enabled)
    except (KeyError, ValueError) as error:
        print(f"GeoWebCache verification failed: {error}", file=sys.stderr)
        return 1
    print(f"  Verified GeoWebCache enabled={str(enabled).lower()} for {LAYER}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
