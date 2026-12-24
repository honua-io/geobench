"""Offline acceptance tests for the native tile delivery tracks."""

import base64
import hashlib
import io
import json
import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mvt_evidence as mvt
import tile_evidence as tiles

try:
    import numpy as np
    from PIL import Image, ImageDraw
except ImportError:
    Image = None


def varint(n):
    return bytes((128 | n % 128,)) + varint(n >> 7) if n >= 128 else bytes((n,))


def field(tag, data):
    if isinstance(data, int):
        return varint(tag * 8) + varint(data)
    return varint(tag * 8 + 2) + varint(len(data)) + data


def scalar(value):
    if isinstance(value, float):
        return b"\x19" + struct.pack("<d", value)
    return field(5, value) if isinstance(value, int) else field(1, value.encode())


TILE = (14, 4824, 6157)
STAMP = "2025-05-29 01:35:30+00"
SOURCE = ["feature_1", "bridge", "active", "2", "14.63", "7389", STAMP, STAMP, "NG", "system"]


def vector(server, *, x=345, y=290, overrides=None, copies=1, omit=None, fid=1):
    honua = server == "honua"
    stamp = "2025-05-29T01:35:30+00:00" if honua else "2025-05-29 01:35:30.0"
    props = dict(feature_name="feature_1", category="bridge", status="active", priority=2,
                 temperature=14.63, population=7389, created_at=stamp, updated_at=stamp,
                 country_code="NG", description="system", id=1)
    if honua:
        props["objectid"] = 1
    props.update(overrides or {})
    if omit:
        del props[omit]
    geom = b"\x09" + b"".join(varint(2 * n if n >= 0 else -2 * n - 1) for n in (x, y))
    tags = b"".join(bytes((i, i)) for i in range(len(props)))
    feature = (b"" if honua else field(1, fid)) + field(2, tags) + field(3, 1) + field(4, geom)
    layer = field(15, 2) + field(1, b"layer" if honua else b"bench_points") + field(2, feature) * copies
    layer += b"".join(field(3, k.encode()) for k in props)
    layer += b"".join(field(4, scalar(v)) for v in props.values())
    return field(3, layer + field(5, 4096))


class VectorReplayTests(unittest.TestCase):
    def test_source_attributes_projection_and_buffer(self):
        source = {1: (344.8, 290.2, SOURCE)}
        with patch.object(mvt, "fixture", return_value={TILE: source}):
            for server in ("honua", "geoserver"):
                mvt.verify_mvt(vector(server), server, TILE)
                for bad in (vector(server, x=347), vector(server, copies=2), vector(server, omit="status"),
                            vector(server, overrides={"category": "park"}), vector(server, copies=0),
                            vector(server, overrides={"temperature": float("nan")}),
                            vector(server, overrides={"created_at": "2025-05-29T01:35:30+01:00"}),
                            vector(server)[:-1], vector(server) * 2, b"\x1a\x80"):
                    with self.subTest(server=server, bad=bad[:20]), self.assertRaises(ValueError):
                        mvt.verify_mvt(bad, server, TILE)
            with self.assertRaisesRegex(ValueError, "identity"):
                mvt.verify_mvt(vector("honua", overrides={"objectid": 4}), "honua", TILE)
            with self.assertRaisesRegex(ValueError, "identity"):
                mvt.verify_mvt(vector("geoserver", fid=2), "geoserver", TILE)
            source[2] = (10, 20, SOURCE)
            with self.assertRaisesRegex(ValueError, "missing"):
                mvt.verify_mvt(vector("honua"), "honua", TILE)
            source[2] = (-104, 20, SOURCE)
            mvt.verify_mvt(vector("geoserver"), "geoserver", TILE)
            with self.assertRaisesRegex(ValueError, "missing"):
                mvt.verify_mvt(vector("honua"), "honua", TILE)
            del source[2]
            source[1] = (-104, 290, SOURCE)
            mvt.verify_mvt(vector("honua", x=-104), "honua", TILE)
            with self.assertRaisesRegex(ValueError, "position"):
                mvt.verify_mvt(vector("geoserver", x=-104), "geoserver", TILE)

    def test_clipping_uses_unrounded_source_coordinates(self):
        for server, clip in (("geoserver", -96), ("honua", -108)):
            source = {1: (clip - 0.02, 290, SOURCE)}
            with self.subTest(server=server), patch.object(mvt, "fixture", return_value={TILE: source}):
                with self.assertRaisesRegex(ValueError, "position"):
                    mvt.verify_mvt(vector(server, x=clip), server, TILE)
                source[1] = (345, 290, SOURCE)
                source[2] = (clip + 0.02, 290, SOURCE)
                with self.assertRaisesRegex(ValueError, "missing"):
                    mvt.verify_mvt(vector(server), server, TILE)

    def test_geowebcache_outer_edges_are_clipped_by_the_metatile(self):
        inside = (4, 5, 6)
        for col, row, x, y in ((4, 6, -104, 0), (5, 4, 0, -104), (7, 6, 4200, 0), (5, 7, 0, 4200)):
            outer = (4, col, row)
            source = {1: (x, y, SOURCE)}
            with self.subTest(tile=outer), patch.object(mvt, "fixture", return_value={inside: source, outer: source}):
                body = vector("geoserver", x=x, y=y)
                mvt.verify_mvt(body, "geoserver", inside)
                with self.assertRaisesRegex(ValueError, "position"):
                    mvt.verify_mvt(body, "geoserver", outer)
                source[1] = (345, 290, SOURCE)
                source[2] = (x, y, SOURCE)
                with self.assertRaisesRegex(ValueError, "missing"):
                    mvt.verify_mvt(vector("geoserver"), "geoserver", inside)
                mvt.verify_mvt(vector("geoserver"), "geoserver", outer)


def metrics(level, count):
    def rate(failed):
        return {"passes": 0, "fails": failed, "value": 0}
    total = count + 5
    tag = "{tile_level:" + level + "}"
    result = {"http_reqs": {"count": total}, "http_reqs{phase:warmup}": {"count": 5},
              "http_reqs" + tag: {"count": count}, "checks": {"passes": total * 3, "fails": 0, "value": 1}}
    for name in ("errors", "http_req_failed"):
        result[name] = rate(total)
        result[name + tag] = rate(count)
    return result


class TileReplayTests(unittest.TestCase):
    @unittest.skipIf(Image is None, "needs Pillow and NumPy")
    def test_wmts_dateline_wrap_accepts_only_fixture_symbols(self):
        half = math.pi * 6378137
        step = half / 512
        coords = {"EPSG:3857": (np.array([-half + 100.25 * step, half - 0.5 * step]),
                                np.array([half / 2 - 100.25 * step, half / 2 - 30.25 * step]))}
        tile = (2, 0, 1)
        image = Image.new("RGBA", (256, 256))
        draw = ImageDraw.Draw(image)
        ink = (45, 105, 165, 255)

        def verify():
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            tiles.verify_wmts(buffer.getvalue(), tile)

        with patch.object(tiles.points, "fixture", return_value=(coords, None, None, None)):
            self.assertCountEqual(zip(*tiles.wmts_centers(tile)), [(100, 100), (-1, 30)])
            draw.ellipse((97, 97, 103, 103), fill=ink)
            verify()
            draw.ellipse((-4, 27, 2, 33), fill=ink)
            verify()
            draw.point((0, 40), fill=ink)
            with self.assertRaisesRegex(ValueError, "unexpected ink"):
                verify()

    @unittest.skipIf(Image is None, "needs Pillow and NumPy")
    def test_world_tile_keeps_both_centers_and_one_copy_per_edge(self):
        half = math.pi * 6378137
        step = half / 128
        coords = {"EPSG:3857": (np.array([-half + 0.5 * step, half - 0.5 * step]),
                                np.array([half - 30.5 * step, half - 90.5 * step]))}
        with patch.object(tiles.points, "fixture", return_value=(coords, None, None, None)):
            self.assertCountEqual(zip(*tiles.wmts_centers((0, 0, 0))),
                                  [(0, 30), (255, 90), (-1, 90), (256, 30)])

    def test_expected_cycle_is_a_prefix_across_vus(self):
        counts = metrics("z14", 13)
        for city, n in zip(tiles.CITIES, (3, 3, 3, 2, 2), strict=True):
            counts["http_reqs{tile_case:z14_" + city + "}"] = {"count": n}
        expected = tiles.expected_samples("mvt-tiles", ["z14"], counts)
        self.assertEqual(list(expected), ["z14_nyc", "z14_paris", "z14_tokyo", "z14_saopaulo", "z14_sydney"])
        self.assertEqual(expected["z14_tokyo"][1], 2)
        for key, bad in (("errors{tile_level:z14}", {"fails": 14}), ("checks", {"value": True}),
                         ("http_reqs{phase:warmup}", {"count": 4}), ("http_req_failed", {"rate": 0.5})):
            with self.subTest(key=key), self.assertRaises(ValueError):
                tiles.expected_samples("mvt-tiles", ["z14"], {**counts, key: {**counts[key], **bad}})
        counts["http_reqs{tile_case:z14_nyc}"]["count"] = 2
        counts["http_reqs{tile_case:z14_sydney}"]["count"] = 3
        with self.assertRaisesRegex(ValueError, "unbalanced"):
            tiles.expected_samples("mvt-tiles", ["z14"], counts)

    def with_errors(self, counts, level, errors, unfinished=0):
        """Turn requests of one level into explicit errors that failed one check each."""
        tag = "{tile_level:" + level + "}"
        for suffix in ("", tag):
            total = counts["http_reqs" + suffix]["count"]
            failed = {"passes": errors, "fails": total - errors, "value": errors / total}
            counts.update({f"{name}{suffix}": dict(failed) for name in ("errors", "explicit_errors", "http_req_failed")})
            counts["requests_started" + suffix] = {"count": total + unfinished}
        checks = 3 * counts["http_reqs"]["count"]
        counts["checks"] = {"passes": checks - errors, "fails": errors, "value": (checks - errors) / checks}
        return counts

    def test_explicit_errors_are_subtracted_from_the_expected_totals(self):
        counts = self.with_errors(metrics("z2", 17), "z2", 2)
        self.assertEqual(["z2"], list(tiles.expected_samples("wmts", ["z2"], counts)))
        for key, bad in (("errors", {"passes": 1, "fails": 21, "value": 1 / 22}), ("checks", {"passes": 66, "fails": 0, "value": 1}),
                         ("checks", {"passes": 59, "fails": 7, "value": 59 / 66}),
                         ("http_req_failed{tile_level:z2}", {"passes": 3, "fails": 14, "value": 3 / 17})):
            with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, "incomplete or failed"):
                tiles.expected_samples("wmts", ["z2"], {**counts, key: bad})

    def test_a_request_that_never_completed_leaves_one_gap_in_the_cycle(self):
        def cycle(*found):
            counts = self.with_errors(metrics("z14", sum(found)), "z14", 0, unfinished=1)
            counts.update({"http_reqs{tile_case:z14_" + city + "}": {"count": n} for city, n in zip(tiles.CITIES, found, strict=True)})
            return tiles.expected_samples("mvt-tiles", ["z14"], counts)

        self.assertEqual(5, len(cycle(3, 2, 3, 3, 3)))
        for found in ((3, 1, 3, 3, 3), (4, 2, 3, 3, 2)):
            with self.subTest(found=found), self.assertRaisesRegex(ValueError, "unbalanced"):
                cycle(*found)

    def test_container_settings_and_native_routes(self):
        entries = ["Limits__Tiles__MaxTileSize=8388608", "TileOptions:TileBuffer=108", "OTHER=ignored"]
        self.assertEqual(tiles.tile_settings(entries), tiles.TILE_SETTINGS)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            tiles.tile_settings(entries + ["tileoptions__tilebuffer=96"])
        self.assertTrue(tiles.route("geoserver", "mvt-tiles", (4, 2, 9)).endswith("@pbf/4/2/6.pbf"))
        self.assertTrue(tiles.route("honua", "mvt-tiles", (4, 2, 9)).endswith("/tile/4/9/2.pbf"))
        self.assertIn("TILEMATRIX=EPSG%3A900913%3A2", tiles.route("geoserver", "wmts", (2, 0, 1)))

    def test_miss_heavy_levels_are_not_a_warm_tier(self):
        def headers(hits, total=10, level="z4"):
            return [{"product": f"{level}_{i}", "scenario": level + "_mvt", "gwc": "HIT" if i < hits else "MISS"}
                    for i in range(total)]

        self.assertIsNone(tiles.cache_tier_problem("warm_tile_cache", headers(9), ["z4"]))
        self.assertIn("8 of 10", tiles.cache_tier_problem("warm_tile_cache", headers(8), ["z4"]))
        # Hits on one level cannot stand in for another.
        self.assertIn("z8", tiles.cache_tier_problem("warm_tile_cache", headers(10) + headers(0, level="z8"), ["z4", "z8"]))
        self.assertIn("no measured", tiles.cache_tier_problem("render_per_request", headers(0), ["z4", "z8"]))
        for cache, expected in (("edge; fwd=miss", False), ("TCP_HIT", True), ("no-hits", False), ("", False)):
            self.assertEqual(tiles.cache_hit({"gwc": "MISS", "cache": cache}), expected)

    def test_only_exact_recorded_tile_requests_qualify(self):
        endpoint = "http://sut:8081"
        job = {"scenarios": {"z2": 10}, "env": {**tiles.REQUEST_ENV["wmts"], "WMTS_SCENARIOS": "z2"}}
        receipt = {"sut_host": "sut", "endpoint": endpoint, "tile_env": tiles.tile_env("wmts", job["env"])}
        url = endpoint + tiles.route("honua", "wmts", (2, 0, 1))
        body = b"mock PNG"
        header = dict(server="honua", track="wmts", product="z2", scenario="z2_tile", iteration=0,
                      request_sha256=hashlib.sha256(url.encode()).hexdigest(), accept="", accept_encoding="",
                      content_type="image/png", content_encoding="", gwc="")

        def sample(warmup=False, **fields):
            if warmup:
                fields["scenario"] = "warmup"
            info = base64.b64encode(json.dumps({**header, **fields}).encode()).decode()
            encoded = " " + base64.b64encode(body).decode() if warmup else ""
            return (f'level=info msg="TILE_SAMPLE {info} {hashlib.sha256(body).hexdigest()}'
                    f'{encoded}" source=console\n')

        with tempfile.TemporaryDirectory() as tmp, patch.object(tiles, "_verified", set()), \
                patch.object(tiles, "verify_wmts") as verify:
            log = Path(tmp) / "raw.log"

            def replay(lines, tier=None, **change):
                log.write_text(lines)
                tiles.verify(log, "honua", "wmts", job, {**receipt, **change}, {"metrics": metrics("z2", 17)}, tier=tier)

            replay(sample(True) + sample())
            verify.assert_called_once_with(body, (2, 0, 1))
            for lines, gaps in ((sample(), ({}, {"z2": 1})), (sample(True), ({"z2": 1}, {}))):
                with self.assertRaises(tiles.MissingSamples) as missing:
                    replay(lines, "no_hit_observed")
                self.assertEqual(gaps, (missing.exception.measured, missing.exception.warmup))
            with self.assertRaisesRegex(ValueError, "declared no_hit_observed"):
                replay(sample(gwc="HIT"), "no_hit_observed")
            other = sample().replace(hashlib.sha256(body).hexdigest(), "0" * 64)
            with self.assertRaisesRegex(ValueError, "changed measured tile sample"):
                replay(sample(True) + other)
            hit = {"gwc": "HIT"}
            replay(sample(True, gwc="MISS") + sample(**hit), "warm_tile_cache")
            replay(sample(True) + sample(), "no_hit_observed")
            for miss in ({"gwc": "MISS"}, {"cache": "edge; fwd=miss"}, {"cache": "TCP_MISS"}, {"cache": "BYPASS"}):
                replay(sample(True) + sample(**miss), "render_per_request")
            replay(sample(True, gwc="MISS") + sample(gwc="MISS"))
            for tier, lines in (("warm_tile_cache", sample(True, **hit) + sample(gwc="MISS")),
                                ("warm_tile_cache", sample(True) + sample()),
                                ("render_per_request", sample(True) + sample()),
                                ("render_per_request", sample(True) + sample(cache="no-hits")),
                                ("no_hit_observed", sample(True) + sample(**hit)),
                                ("no_hit_observed", sample(True, **hit) + sample()),
                                ("render_per_request", sample(True) + sample(**hit)),
                                ("render_per_request", sample(True) + sample(cache="edge; hit")),
                                ("render_per_request", sample(True) + sample(age="0"))):
                with self.subTest(tier=tier), self.assertRaisesRegex(ValueError, f"declared {tier}"):
                    replay(lines, tier)
            for bad in ("", sample() * 2, sample(product="z1"), sample(request_sha256="0" * 64),
                        sample(iteration=False), sample(content_type="text/plain"),
                        sample().replace(hashlib.sha256(body).hexdigest(), "0" * 64)):
                with self.subTest(bad=bad[:25]), self.assertRaises(ValueError):
                    replay(sample(True) + bad)
            for change in ({"endpoint": "http://sut:8082"}, {"tile_env": {}}):
                with self.assertRaisesRegex(ValueError, "endpoint"):
                    replay(sample(True) + sample(), **change)
