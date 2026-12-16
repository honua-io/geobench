import argparse
import hashlib
import importlib.util
import json
import os
import runpy
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from raster_evidence import compare_raster_samples, raster_shape
from raster_source_evidence import aligned_request_url, audited_shape_entries, compare_raster_evidence

AUDIT = runpy.run_path(str(SCRIPTS / "response-shape-audit.py"))
FAIRNESS = runpy.run_path(str(SCRIPTS / "audit-fairness.py"))
REPORT = runpy.run_path(str(SCRIPTS / "generate-report.py"))


def png(width=2, height=2, level=1, samples=None, rgba=False):
    def chunk(kind, data):
        payload = kind + data
        return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload))

    stride = width * (4 if rgba else 1)
    samples = bytes(stride * height) if samples is None else samples
    scanlines = b"".join(b"\x00" + samples[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6 if rgba else 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(scanlines, level)) + chunk(b"IEND", b""))


def tiff_header(endian, big, width=256, height=512):
    def pack(fmt, *values):
        return struct.pack(endian + fmt, *values)

    prefix = b"II" if endian == "<" else b"MM"
    header = pack("HHHQ", 43, 8, 0, 16) if big else pack("HI", 42, 8)
    entries = []
    for tag, value in [(256, width), (257, height)]:
        # Test inline values of different sizes and alignment on either endianness.
        short = tag == 256
        kind = 3 if short else (16 if big else 4)
        entries.append(pack("HHQ" if big else "HHI", tag, kind, 1) +
                       pack("H" if short else ("Q" if big else "I"), value).ljust(8 if big else 4, b"\0"))
    return prefix + header + pack("Q" if big else "H", 2) + b"".join(entries) + bytes(8 if big else 4)


def summarize(body, fmt="png", dims=(2, 2), status=200):
    spec = {
        "family": "raster", "suite": "cog-export", "protocol": "imageserver", "request": "small",
        "url": "http://sample", "expected_format": fmt, "expected_dimensions": {"width": dims[0], "height": dims[1]},
        "status": status, "content_type": "application/octet-stream",
    }
    return AUDIT["summarize_entry"](spec, body, None)


class RasterEvidenceTests(unittest.TestCase):
    def test_geoserver_setup_probe_validates_dimensions_and_surfaces_service_exception(self):
        with tempfile.TemporaryDirectory() as temp:
            sample = Path(temp) / "probe.tif"
            command = [sys.executable, str(SCRIPTS / "raster_evidence.py"), str(sample), "64", "64"]
            service_exception = (
                b"<ServiceExceptionReport><ServiceException>Unknown coverage</ServiceException>"
                b"</ServiceExceptionReport>"
            )
            for body, error in [
                (tiff_header(">", True, 64, 64), None),
                (tiff_header("<", False, 64, 32), "64x32"),
                (service_exception, "Unknown coverage"),
                (b"<malformed", "bytes=10"),
            ]:
                with self.subTest(error=error):
                    sample.write_bytes(body)
                    result = subprocess.run(command, capture_output=True, text=True, check=False)
                    if error is None:
                        self.assertEqual(0, result.returncode, result.stderr)
                    else:
                        self.assertNotEqual(0, result.returncode)
                        self.assertIn(error, result.stderr)

    def test_little_and_big_endian_classic_tiff_and_bigtiff(self):
        for endian in ("<", ">"):
            for big in (False, True):
                with self.subTest(endian=endian, big=big):
                    blob = tiff_header(endian, big)
                    evidence = raster_shape(blob)
                    self.assertEqual({"width": 256, "height": 512}, evidence["dimensions"])
                    self.assertEqual(("bigtiff" if big else "tiff") + ("-le" if endian == "<" else "-be"),
                                     evidence["signature"])
                    self.assertIsNone(raster_shape(blob[:-1])["dimensions"])
                    self.assertIsNone(raster_shape(tiff_header(endian, big, width=0))["dimensions"])
        self.assertIsNone(raster_shape(b"II*\x00\xff\xff\xff\xff")["dimensions"])
        self.assertIsNone(raster_shape(b"II+\x00\x01" + bytes(60))["dimensions"])

    def test_formats_and_dimensions_checked_independently_of_mime(self):
        for body, fmt, dims, status in [(b"<ServiceException/>", "tiff", (2, 2), 200),
                                         (png(), "tiff", (2, 2), 200), (png(), "png", (9, 2), 200),
                                         (png(), "png", (2, 2), 404), (png()[:24], "png", (2, 2), 200)]:
            with self.subTest(fmt=fmt, dims=dims, status=status):
                row = summarize(body, fmt, dims, status)
                self.assertFalse(row["raster_header_valid"])
                self.assertEqual("unverified", row["decoded_pixels"]["status"])
        with patch.dict(sys.modules, {"rasterio": None}):
            valid = summarize(png())
        for consumer in (FAIRNESS, REPORT):
            self.assertEqual("Partial", consumer["compare_shape_group"]([valid, valid])[0])
            self.assertEqual("Not comparable", consumer["compare_shape_group"]([valid, row])[0])
        self.assertTrue(valid["raster_header_valid"])
        self.assertEqual("unavailable", valid["decoded_pixels"]["status"])

    def test_wms_audit_uses_k6_layer_and_path_defaults_and_overrides(self):
        for name, path, layer in (
            ("honua", "/ogc/services/default/wms", "default:bench_points"),
            ("geoserver", "/geoserver/wms", "geobench:bench_points"),
            ("qgis", "/ows/", "bench_points"),
        ):
            server = AUDIT["ServerConfig"](name, "http://unit")
            overrides = {f"{name.upper()}_WMS_LAYER": "custom:a & b", f"{name.upper()}_WMS_PATH": "/custom/wms",
                         "QGIS_MAP_PATH": "/maps/test project.qgs"}
            for values in ({}, overrides):
                with self.subTest(name=name, values=values), patch.dict(os.environ, values, clear=True):
                    rows = AUDIT["raster_requests"](server, ["wms-getmap", "wms-reprojection"])
                    rows += AUDIT["wms_getfeatureinfo_requests"](server)
                    rows += AUDIT["wms_filtered_requests"](server)
                    self.assertEqual(3 if name == "qgis" else 6, len(rows))
                    for row in rows:
                        url = urlsplit(row["url"])
                        self.assertEqual("/custom/wms" if values else path, url.path)
                        query = parse_qs(url.query)
                        self.assertEqual(["custom:a & b" if values else layer], query["LAYERS"])
                        if row["suite"] == "wms-getfeatureinfo":
                            self.assertEqual(query["LAYERS"], query["QUERY_LAYERS"])
                        if name == "qgis":
                            self.assertEqual([values.get("QGIS_MAP_PATH", "/etc/qgisserver/geobench.qgs")], query["MAP"])

    def test_coverage_scenarios_match_k6_dimensions_and_server_overrides(self):
        values = {"WCS_SCENARIOS": "small,large", "COG_EXPORT_SCENARIOS": "hd512",
                  "HONUA_WCS_PATH": "/custom", "WCS_COVERAGE": "both", "GEOSERVER_WCS_COVERAGE": "gs:layer",
                  "COG_EXPORT_FORMAT": "geotiff", "HONUA_COG_SERVICE_ID": "folder/image"}
        with patch.dict(os.environ, values, clear=True):
            for server in ("honua", "geoserver"):
                conf = AUDIT["ServerConfig"](server, "http://unit")
                small, large = AUDIT["coverage_requests"](conf, "wcs")
                self.assertEqual(["small", "large"], [small["request"], large["request"]])
                url = urlsplit(small["url"])
                query = parse_qs(url.query)
                if server == "honua":
                    self.assertEqual(["EPSG:4326"], query["CRS"])
                    self.assertEqual(["139.232500,35.232500,139.332500,35.332500"], query["BBOX"])
                    self.assertEqual(["both"], query["COVERAGE"])
                else:
                    self.assertEqual(["2.0.1"], query["VERSION"])
                    self.assertEqual(["Long(139.232500,139.332500)", "Lat(35.232500,35.332500)"], query["SUBSET"])
                    self.assertEqual(["gs__layer"], query["COVERAGEID"])
                    native = parse_qs(urlsplit(aligned_request_url(small, "1,2,3,4", 64, server)).query)
                    self.assertEqual(["Long(1,3)", "Lat(2,4)"], native["SUBSET"])
                    self.assertEqual(["i(64),j(64)"], native["SCALESIZE"])
                    self.assertNotIn("BBOX", native)
                self.assertEqual("/custom" if server == "honua" else "/geoserver/wcs", url.path)
                self.assertEqual("tiff", large["expected_format"])
                hd, = AUDIT["coverage_requests"](conf, "cog-export")
                url = urlsplit(hd["url"])
                query = parse_qs(url.query)
                if server == "honua":
                    self.assertEqual("/rest/services/folder%2Fimage/ImageServer/exportImage", url.path)
                    self.assertEqual(["512,512"], query["size"])
                    self.assertEqual(["RSP_NearestNeighbor"], query["interpolation"])
                    self.assertEqual(["tiff"], query["format"])
                else:
                    self.assertEqual(["i(512),j(512)"], query["SCALESIZE"])
                    self.assertEqual(["image/tiff"], query["FORMAT"])
                self.assertEqual({"width": 512, "height": 512}, hd["expected_dimensions"])

    def test_geoserver_uses_shared_coverage_override_for_both_raster_tracks(self):
        with patch.dict(os.environ, {"WCS_COVERAGE": "geobench:custom"}, clear=True):
            server = AUDIT["ServerConfig"]("geoserver", "http://unit")
            for suite in ("wcs", "cog-export"):
                request = AUDIT["coverage_requests"](server, suite)[0]
                self.assertEqual(["geobench__custom"], parse_qs(urlsplit(request["url"]).query)["COVERAGEID"])

    def test_end_to_end_writes_both_products_and_reports_each_failed_request(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"WCS_SCENARIOS": ""}, clear=True):
            for server in ("honua", "geoserver"):
                path = Path(temp) / f"{server}-response-shapes.json"
                args = ["audit", "--server", server, "--tests", "wcs", "cog-export", "--output", str(path)]
                with patch.object(sys, "argv", args), patch.dict(
                    AUDIT["main"].__globals__, {"http_get": Mock(side_effect=OSError)}
                ):
                    self.assertEqual(0, AUDIT["main"]())
                entries = json.loads(path.read_text())["entries"]
                self.assertEqual(7, len(entries))
                self.assertTrue(all(e["status"] == "error" and e["raster_header_valid"] is False for e in entries))
            findings = []
            FAIRNESS["audit_payload_shapes"](findings, Path(temp), ["honua", "geoserver"], {"audit_shapes": 1},
                                             argparse.Namespace(strict_payload_comparable=True))
            self.assertEqual(7, len(findings))
            self.assertTrue(all(level == "FAIL" for level, note in findings))

    def test_coverage_gaps_and_header_only_results_fail_strict_comparison(self):
        with patch.dict(sys.modules, {"rasterio": None}):
            row = summarize(png())
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "honua-response-shapes.json").write_text(json.dumps({"entries": [row]}))
            (directory / "geoserver-response-shapes.json").write_text(json.dumps({"entries": []}))
            findings = []
            FAIRNESS["audit_payload_shapes"](findings, directory, ["honua", "geoserver"],
                                             {"audit_shapes": 1, "tests": {
                                                 "wcs": {}, "cog-export": {"selected_scenarios": ["small", "hd512"]},
                                             }},
                                             argparse.Namespace(strict_payload_comparable=True))
            self.assertTrue(all(level == "FAIL" for level, note in findings))
            notes = " ".join(note for level, note in findings)
            for message in ("geoserver/cog-export/small", "honua/cog-export/hd512", "geoserver/cog-export/hd512",
                            "honua/wcs", "geoserver/wcs", "pixels are unverified"):
                self.assertIn(message, notes)
            lines = []
            REPORT["add_payload_comparability_section"](lines, {"honua": [row], "geoserver": [row]},
                                                        ["honua", "geoserver"])
            self.assertIn("Partial", "\n".join(lines))
            self.assertIn("pixels are unverified", "\n".join(lines))

    def test_source_attestations_gate_each_coverage_scenario_in_fairness_and_report(self):
        dims = {"width": 2, "height": 2}
        band = {"dtype": "uint16", "sample_sha256": "1" * 64, "mask_sha256": "2" * 64,
                "color": "gray", "invalid_pixels": 0}
        product = {"family": "raster", "request": "small", "status": 200, "raster_header_valid": True,
                   "dimensions": dims, "image_format": "tiff", "decoded_pixels": {
                       "status": "decoded", "crs": "EPSG:4326", "transform": [-2, 1, 0, 2, 0, -1], "bands": [band],
                   }}
        servers = ["honua", "geoserver"]

        def write_audit(folder, server, wcs_status="verified", export_status="verified", digest="d" * 64,
                        legacy=False, distinct_export_coverage=False):
            wcs = {"suite": "wcs", "protocol": "wcs", "url": f"http://{server}/wcs?COVERAGE=base"}
            if server == "honua":
                export = {"suite": "cog-export", "protocol": "imageserver", "url": f"http://{server}/export?f=image"}
            else:
                export = {**wcs, "suite": "cog-export"}
                if distinct_export_coverage:
                    export["url"] += "-alternate"
            audit = {"server": server, "entries": [{**product, **spec} for spec in (wcs, export)]}
            if not legacy:
                probes = {}
                for spec, status in ((wcs, wcs_status), (export, export_status)):
                    if status is None:
                        continue
                    url = aligned_request_url(spec, "0,1,2,3", 64, server)
                    probes[url] = {"protocol": spec["protocol"], "url": url, "status": status}
                audit["raster_source"] = {
                    "source_sha256": digest, "valid_pixels": 4096, "window": {"size": 64, "bbox": "0,1,2,3"},
                    "endpoints": list(probes.values()),
                    "status": "verified" if {wcs_status, export_status} == {"verified"} else "unverified",
                }
            (folder / f"{server}-response-shapes.json").write_text(json.dumps(audit))

        def verdicts(folder, failed_suites):
            findings = []
            FAIRNESS["audit_payload_shapes"](findings, folder, servers, {"audit_shapes": 1},
                                             argparse.Namespace(strict_payload_comparable=True))
            self.assertCountEqual(failed_suites, [next(s for s in ("wcs", "cog-export") if f"{s}/small" in note)
                                                   for severity, note in findings if severity == "FAIL"])
            lines = []
            REPORT["add_payload_comparability_section"](lines, REPORT["collect_shape_audits"](folder), servers)
            return {row[1].strip().split(" / ")[0]: row[3].strip()
                    for row in (line.split("|") for line in "\n".join(lines).splitlines()) if len(row) > 3
                    and row[1].strip().endswith(" / small")}

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_audit(folder, "geoserver")
            write_audit(folder, "honua", export_status=None)
            self.assertEqual({"wcs": "Comparable", "cog-export": "Partial"}, verdicts(folder, ["cog-export"]))

            # Mutually identical decoded products can both be wrong against the staged source.
            for server in servers:
                write_audit(folder, server, "mismatch", "mismatch")
            rejected = {"wcs": "Not comparable", "cog-export": "Not comparable"}
            self.assertEqual(rejected, verdicts(folder, list(rejected)))

            write_audit(folder, "honua")
            write_audit(folder, "geoserver", digest="a" * 64)
            self.assertEqual(rejected, verdicts(folder, list(rejected)))

            write_audit(folder, "geoserver", legacy=True)
            partial = {"wcs": "Partial", "cog-export": "Partial"}
            self.assertEqual(partial, verdicts(folder, list(partial)))

            # Reusing the WCS handler does not establish source identity for another coverage ID.
            write_audit(folder, "geoserver", export_status=None, distinct_export_coverage=True)
            self.assertEqual({"wcs": "Comparable", "cog-export": "Partial"}, verdicts(folder, ["cog-export"]))

    @unittest.skipUnless(importlib.util.find_spec("rasterio"), "optional Rasterio decoder")
    def test_aligned_mismatch_diagnosis_reuses_reply_and_keeps_strict_source_gate(self):
        import numpy as np
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin

        def tiff(values, transform):
            with MemoryFile() as mem:
                with mem.open(driver="GTiff", width=values.shape[1], height=values.shape[0], count=1, dtype="uint16",
                              nodata=0, crs="EPSG:4326", transform=transform) as ds:
                    ds.write(values, 1)
                return mem.read()

        raw = np.indices((600, 600)).sum(axis=0) + 1
        centers = np.floor((np.arange(256) + 0.5) * 600 / 256).astype(int)
        exact = raw[np.ix_(centers, centers)]
        skipped = centers // 2 * 2
        decimated = raw[np.ix_(skipped, skipped)]
        grid = from_origin(-61.1, 31.1, 30 / 256, 30 / 256)
        shifted = from_origin(-61.15, 31.15, 30 / 256, 30 / 256)
        native = from_origin(-61.1, 31.1, 0.05, 0.05)
        start = (600 - 64) // 3
        crop = from_origin(-61.1 + start * 0.05, 31.1 - start * 0.05, 0.05, 0.05)
        control = tiff(raw[start:start + 64, start:start + 64], crop)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.tif"
            source.write_bytes(tiff(raw, native))
            output = Path(folder) / "audit.json"
            env = {"GEOBENCH_RASTER_PATH": str(source), "RASTER_WINDOW_MODE": "aligned",
                   "WCS_SCENARIOS": "large", "COG_EXPORT_SCENARIOS": "large", "COG_EXPORT_FORMAT": "tiff"}
            argv = ["audit", "--server", "geoserver", "--tests", "wcs", "cog-export", "--output", str(output)]
            replies = [tiff(decimated, shifted), tiff(exact, grid), control]
            fetch = Mock(side_effect=[(200, "image/tiff", reply) for reply in replies])
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", argv), \
                    patch.dict(AUDIT["main"].__globals__, http_get=fetch):
                self.assertEqual(0, AUDIT["main"]())
            self.assertEqual(3, fetch.call_count)  # Both products and a single shared native control.
            wrong, correct = audited_shape_entries(json.loads(output.read_text()), "geoserver")
        diff = wrong["source_difference"]
        self.assertEqual(65536, diff["pixels"])
        self.assertEqual(49152, diff["different_samples"])
        self.assertEqual(0, diff["different_masks"])
        self.assertTrue(diff["matches_stride_2_samples_and_mask"])
        self.assertAlmostEqual(-0.05, diff["transform_delta"][0])
        self.assertAlmostEqual(0.05, diff["transform_delta"][3])
        self.assertNotIn("source_difference", correct)
        self.assertEqual("Not comparable", compare_raster_evidence([wrong, wrong])[0])
        self.assertEqual("Comparable", compare_raster_evidence([correct, correct])[0])

    @unittest.skipUnless(importlib.util.find_spec("rasterio"), "optional Rasterio decoder")
    def test_png_compression_independent_pixel_comparison_and_truncated_body(self):
        first, second = (summarize(png(level=level, samples=b"\0\1\2\3")) for level in (0, 9))
        self.assertNotEqual(first["sha256"], second["sha256"])
        self.assertEqual("Comparable", compare_raster_samples([first, second])[0])
        band, = first["decoded_pixels"]["bands"]
        self.assertEqual(hashlib.sha256(bytes([0, 1, 2, 3])).hexdigest(), band["sample_sha256"])
        self.assertEqual(hashlib.sha256(b"\xff" * 4).hexdigest(), band["mask_sha256"])
        changed = summarize(png(samples=b"\0\1\2\4"))
        self.assertEqual("Not comparable", compare_raster_samples([first, changed])[0])
        transparent = summarize(png(rgba=True))
        self.assertEqual("Partial", compare_raster_samples([transparent, transparent])[0])
        truncated = summarize(png()[:33])
        self.assertTrue(truncated["raster_header_valid"])
        self.assertEqual("error", truncated["decoded_pixels"]["status"])
        self.assertEqual("Not comparable", compare_raster_samples([first, truncated])[0])

    @unittest.skipUnless(importlib.util.find_spec("rasterio"), "optional Rasterio decoder")
    def test_tiff_native_samples_nodata_and_masks(self):
        import numpy as np
        from rasterio.io import MemoryFile
        from rasterio.transform import from_origin

        def image(nodata, values, compression, x=10, crs="EPSG:4326"):
            with MemoryFile() as mem:
                with mem.open(driver="GTiff", width=2, height=2, count=1, dtype="int16", nodata=nodata,
                              compress=compression, crs=crs, transform=from_origin(x, 10, 1, 1)) as ds:
                    ds.write(np.array(values, dtype="int16").reshape(2, 2), 1)
                return summarize(mem.read(), "tiff")

        values = [2, -9999, 4, 5]
        first = image(-9999, values, "NONE")
        second = image(-9999, values, "DEFLATE")
        self.assertNotEqual(first["sha256"], second["sha256"])
        self.assertEqual("Comparable", compare_raster_samples([first, second])[0])
        band, = first["decoded_pixels"]["bands"]
        self.assertEqual((-9999, 1), (band["nodata"], band["invalid_pixels"]))
        self.assertEqual(hashlib.sha256(struct.pack("<4h", *values)).hexdigest(), band["sample_sha256"])
        self.assertEqual(hashlib.sha256(bytes([255, 0, 255, 255])).hexdigest(), band["mask_sha256"])
        self.assertEqual("Not comparable", compare_raster_samples([first, image(4, values, "NONE")])[0])
        for shifted in (image(-9999, values, "NONE", x=10.5), image(-9999, values, "NONE", crs="EPSG:3857")):
            self.assertEqual("Not comparable", compare_raster_samples([first, shifted])[0])
        self.assertEqual("Partial", compare_raster_samples([first, image(-9999, values, "NONE", crs=None)])[0])
        empty = image(-9999, [-9999] * 4, "NONE")
        self.assertEqual("Partial", compare_raster_samples([empty, empty])[0])
