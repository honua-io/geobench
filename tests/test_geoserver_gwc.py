"""Require an unambiguous, verified cache policy before starting a benchmark."""

import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import geoserver_gwc as gwc

PATH = "gwc/rest/layers/geobench:bench_points.xml"
ON = (b"<GeoServerLayer><id>LayerInfoImpl-123</id><enabled>true</enabled>"
      b"<name>geobench:bench_points</name><mimeFormats><string>image/png</string></mimeFormats>"
      b"<gridSubsets><gridSubset><gridSetName>EPSG:4326</gridSetName></gridSubset></gridSubsets>"
      b"</GeoServerLayer>")
OFF = ON.replace(b"true", b"false")


class GeoWebCacheTests(unittest.TestCase):
    def test_changes_only_the_flag_then_reads_back_for_both_policies(self):
        for enabled, before, after in [(False, ON, OFF), (True, OFF, ON)]:
            with self.subTest(enabled=enabled):
                request = Mock(side_effect=[before, b"", after])
                gwc.configure(request, enabled=enabled)
                body = request.call_args_list[1].args[1]
                self.assertEqual(request.call_args_list, [call(PATH), call(PATH, body), call(PATH)])
                self.assertEqual(ET.tostring(ET.fromstring(body)), after)

    def test_already_correct_policy_does_not_replace_layer(self):
        for enabled, data in [(False, OFF), (True, ON)]:
            request = Mock(return_value=data)
            gwc.configure(request, enabled=enabled)
            request.assert_called_once_with(PATH)

    def test_rejects_unverifiable_layer_before_write_or_on_readback(self):
        for invalid in [b"", b"<!DOCTYPE GeoServerLayer>" + ON, ON.replace(b"GeoServerLayer", b"other"),
                        ON.replace(b"bench_points", b"other"), ON.replace(b"<name>", b"<name/><name>"),
                        ON.replace(b"<enabled>true</enabled>", b""),
                        ON.replace(b"<enabled>", b"<enabled>false</enabled><enabled>"),
                        ON.replace(b"true", b"1"), ON.replace(b"true", b"false<nested/>")]:
            with self.subTest(invalid=invalid):
                request = Mock(return_value=invalid)
                with self.assertRaises(ValueError):
                    gwc.configure(request, enabled=False)
                request.assert_called_once_with(PATH)
                with self.assertRaises(ValueError):
                    gwc.configure(Mock(side_effect=[ON, b"", invalid]), enabled=False)

    def test_ignored_write_and_http_errors_fail_setup(self):
        for replies in [[ON, b"", ON], [OFF, b"", OFF], [ValueError("HTTP 404")],
                        [ON, ValueError("HTTP 500")], [ON, b"", ValueError("HTTP 401")]]:
            with self.subTest(replies=replies), self.assertRaises(ValueError):
                gwc.configure(Mock(side_effect=replies), enabled=replies[0] == OFF)
