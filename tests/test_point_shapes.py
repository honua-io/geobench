"""Offline tests for the paired, standard-profile OGC and WFS replay."""
import importlib
import json
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
shapes = importlib.import_module("response-shape-audit")
audit = importlib.import_module("audit-fairness")

SERVERS = ("honua", "geoserver")


def server_config(name):
    return shapes.ServerConfig(name, "http://localhost:8081" if name == "honua" else "http://localhost:8082")


def row(identifier, server, suite):
    name = f"bench_points.{identifier}"
    if server == "honua":
        name = f"default.{name}" if suite.startswith("wfs-") else identifier
    xy = [72.47699, -5.462423] if suite.startswith("wfs-") else [139.69, 35.69]
    return {
        "type": "Feature", "id": name,
        "geometry": {"type": "Point", "coordinates": list(shapes.WFS_ANCHORS.get(identifier, xy))},
        "properties": {
            "category": "park", "country_code": "US", "created_at": "2024-01-01", "description": "sample",
            "feature_name": f"feature_{identifier}", "id": identifier, "population": 100, "priority": 1,
            "status": "active", "temperature": 26.5, "updated_at": "2024-01-02",
        },
    }


def sample(server, suite, scenario, mutate=None, *, first=None, offset=None):
    spec = shapes.point_request(server_config(server), suite, scenario, offset)
    matched = shapes.POINT_COUNTS[suite][scenario]
    if first is None:
        first = 54800 if scenario == "like" else 10_000
    if suite == "pagination":
        first = (shapes.PAGE_OFFSETS[scenario] if offset is None else offset) + 1
        ids = range(first, min(first + 100, matched + 1))
    else:
        ids = shapes.SHORT_POINT_IDS.get((suite, scenario), range(first, first + 100))
    if server == "geoserver" and suite != "pagination":
        ids = list(reversed(ids))
    payload = {
        "type": "FeatureCollection", "numberMatched": matched, "numberReturned": len(ids),
        "features": [row(identifier, server, suite) for identifier in ids],
    }
    if server == "geoserver":
        payload.update(totalFeatures=matched, timeStamp="2026-12-18T00:00:00Z")
    else:
        payload["links"] = []
    if mutate:
        mutate(payload)
    return shapes.summarize_entry({**spec, "status": 200, "content_type": "application/json"},
                                  json.dumps(payload).encode(), payload)


def findings(samples, tests, *, strict=True, servers=SERVERS):
    with TemporaryDirectory() as temp:
        for server, entries in samples.items():
            (Path(temp) / f"{server}-response-shapes.json").write_text(json.dumps({"server": server, "entries": entries}))
        result = []
        audit.audit_payload_shapes(result, Path(temp), list(servers), {"audit_shapes": 1, "tests": tests},
                                   SimpleNamespace(strict_payload_comparable=strict))
        return result


def selected(suite, *names):
    key = "concurrent_workloads" if suite == "concurrent" else "selected_scenarios"
    return {suite: {key: list(names)}}


def sql_row(identifier, xy, category="park", temperature="26.50"):
    return (
        f"feature_{identifier}\t{category}\tactive\t1\t{temperature}\t100\t2024-01-01 00:00:00+00\t"
        f"2024-01-02 00:00:00+00\tUS\tsample\tSRID=4326;POINT({xy})"
    ).encode()


@contextmanager
def pinned_fixture(suite, scenario):
    """Small, independently serialized COPY rows for the synthetic probe pages."""
    xy = "72.476990 -5.462423" if suite.startswith("wfs-") else "139.690000 35.690000"
    data = b"".join(sql_row(i, xy) + b"\n" for i in range(1, 206))
    pin = shapes.sha256_bytes(data)
    tests = selected(suite, scenario)
    tests[suite]["point_query_env"] = {"GEOBENCH_POINT_FIXTURE_SHA256": pin}
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "init.sql"
        source.write_bytes(data)
        with (patch.object(shapes, "POINT_SQL", source), patch.object(shapes, "SMALL", pin),
              patch.dict(os.environ, GEOBENCH_POINT_FIXTURE_SHA256=pin)):
            try:
                yield tests, source
            finally:
                shapes.point_fixture_rows.cache_clear()


@patch.dict(os.environ, GEOBENCH_POINT_FIXTURE_SHA256="")
class PointShapeTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_probe_urls_match_selected_timed_variants_and_axis_order(self):
        for server in SERVERS:
            config = server_config(server)
            probes = shapes.feature_requests(config, list(shapes.POINT_COUNTS))
            params = {(r["suite"], r["request"]): parse_qs(urlsplit(r["url"]).query) for r in probes}
            self.assertEqual(len(probes), 20)
            self.assertEqual(params["attribute-filter", "like"]["filter"], [r"feature_name LIKE 'feature\_548%'"])
            self.assertIn("<fes:Literal>park</fes:Literal>", params["wfs-filtered", "equality"]["FILTER"][0])
            self.assertEqual(params["spatial-bbox", "small"]["bbox"], ["139.6400,35.6400,139.7400,35.7400"])
            self.assertEqual(params["concurrent", "bbox"]["bbox"], params["spatial-bbox", "medium"]["bbox"])
            bbox = ("-5.51242,72.42699,-5.41242,72.52699" if server == "honua"
                    else "72.42699,-5.51242,72.52699,-5.41242,EPSG:4326")
            self.assertEqual(params["wfs-getfeature", "small"]["BBOX"], [bbox])
            for scenario, offset in (("shallow", 100), ("medium", 10000), ("deep", 90000)):
                page = params["pagination", scenario]
                self.assertEqual(page["offset" if server == "honua" else "startIndex"], [str(offset)])
                self.assertEqual(page["sortby"], ["id"])
            with patch.dict(os.environ, WFS_GETFEATURE_SCENARIOS="small", CONCURRENT_WORKLOADS="equality"):
                subset = shapes.feature_requests(config, ["wfs-getfeature", "concurrent"])
                self.assertEqual([(r["suite"], r["request"]) for r in subset],
                                 [("concurrent", "equality"), ("wfs-getfeature", "small")])

    @patch("urllib.request.build_opener")
    def test_identity_encoding_required(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.headers = {"Content-Encoding": "gzip"}
        with self.assertRaisesRegex(ValueError, "encoding"):
            shapes.http_get_json("http://example.test/items", point=True)
        self.assertEqual(opener.return_value.open.call_args.args[0].get_header("Accept-encoding"), "identity")

    def test_duplicate_json_keys_are_rejected_at_capture_and_replay(self):
        body = b'{"features":[{"properties":{"id":1,"id":2}}]}'
        with (
            patch.object(shapes, "http_get", return_value=(200, "application/json", body)),
            self.assertRaisesRegex(ValueError, "duplicate"),
        ):
            shapes.http_get_json("http://localhost:8081/items", point=True)
        with TemporaryDirectory() as tmp:
            result = []
            for server in SERVERS:
                probe = sample(server, "wfs-getfeature", "small")
                text = json.dumps({"server": server, "entries": [probe]})
                text = text.replace('"status": 200', '"status": 500, "status": 200')
                (Path(tmp) / f"{server}-response-shapes.json").write_text(text)
            audit.audit_payload_shapes(result, Path(tmp), list(SERVERS),
                                       {"audit_shapes": 1, "tests": selected("wfs-getfeature", "small")},
                                       SimpleNamespace(strict_payload_comparable=True))
            self.assertTrue(any(s == "FAIL" and "duplicate" in note for s, note in result))

    def test_standard_preflight_origin_bound_to_server_for_strict_or_pinned_samples(self):
        tests = selected("wfs-getfeature", "small")
        samples = {server: [sample(server, "wfs-getfeature", "small")] for server in SERVERS}
        for server in SERVERS:
            probe = samples[server][0]
            original = probe["url"]
            expected = server_config(server).base_url
            other = server_config("honua" if server == "geoserver" else "geoserver").base_url
            for origin in (other, expected.replace("http:", "https:"), expected.replace("localhost", "user@localhost"),
                           expected.replace("localhost", "localhost.evil"), "http://example.test"):
                with self.subTest(server=server, origin=origin):
                    probe["url"] = original.replace(expected, origin)
                    self.assertTrue(any(s == "FAIL" and "endpoint" in note for s, note in findings(samples, tests)))
            self.assertEqual(findings(samples, tests, strict=False), [])
            probe["url"] = original
        with pinned_fixture("pagination", "shallow") as (tests, _):
            samples = {server: [sample(server, "pagination", "shallow")] for server in SERVERS}
            probe = samples["honua"][0]
            probe["url"] = probe["url"].replace("localhost", "example.test")
            self.assertTrue(any("endpoint" in note for _, note in findings(samples, tests, strict=False)))

    def test_geoserver_loopback_binding_replays_only_on_the_standard_port(self):
        with pinned_fixture("pagination", "shallow") as (tests, _):
            samples = {server: [sample(server, "pagination", "shallow")] for server in SERVERS}
            probe = samples["geoserver"][0]
            with patch.dict(os.environ, GEOSERVER_URL="http://127.0.0.1:8082"):
                spec = shapes.point_request(shapes.server_config("geoserver"), "pagination", "shallow")
            for strict in (True, False):
                with self.subTest(strict=strict):
                    probe["url"] = spec["url"]
                    self.assertEqual(findings(samples, tests, strict=strict), [])
                    for origin in ("http://127.0.0.1:8081", "http://127.0.0.2:8082", "https://127.0.0.1:8082"):
                        probe["url"] = spec["url"].replace("http://127.0.0.1:8082", origin)
                        self.assertTrue(any("endpoint" in note for _, note in findings(samples, tests, strict=strict)))

    def test_receipt_requires_json_media_positive_byte_count_and_body_digest(self):
        tests = selected("wfs-getfeature", "small")
        samples = {server: [sample(server, "wfs-getfeature", "small")] for server in SERVERS}
        samples["honua"][0]["content_type"] = "Application/Geo+JSON; charset=UTF-8"
        self.assertEqual(findings(samples, tests), [])
        for key, value in (("bytes", True), ("bytes", 0), ("bytes", -1), ("bytes", "100"),
                           ("content_type", None), ("content_type", "application/xml"),
                           ("sha256", None), ("sha256", "x" * 64), ("sha256", "a" * 63),
                           ("sha256", shapes.sha256_bytes(b"")), ("status", 200.0)):
            with self.subTest(key=key, value=value):
                probe = {**samples["honua"][0], key: value}
                result = findings({**samples, "honua": [probe]}, tests)
                self.assertIn("FAIL", {s for s, _ in result})

    def test_every_pair_tolerates_namespace_metadata_and_unsorted_results(self):
        tests = {}
        samples = {server: [] for server in SERVERS}
        for suite, scenarios in shapes.POINT_COUNTS.items():
            tests.update(selected(suite, *scenarios))
            for server in SERVERS:
                samples[server].extend(sample(server, suite, name) for name in scenarios)
        with patch.dict(os.environ, PAGINATION_DEEP_OFFSET="3", WFS_FILTERED_SCENARIOS="like"):
            self.assertEqual(findings(samples, tests), [])

    def test_equivalent_timestamp_number_and_coordinate_spellings_match(self):
        def honua(payload):
            payload["features"][0]["properties"].update(temperature=26)

        def geoserver(payload):
            feature = payload["features"][0]
            feature["properties"].update(temperature=26.0, created_at="2023-12-31T19:00:00.000-05:00",
                                         updated_at="2024-01-02T00:00:00Z")
            feature["geometry"]["coordinates"][0] += 1e-12
            feature["properties"] = dict(reversed(feature["properties"].items()))

        samples = {"honua": [sample("honua", "wfs-getfeature", "small", honua)],
                   "geoserver": [sample("geoserver", "wfs-getfeature", "small", geoserver)]}
        self.assertEqual(findings(samples, selected("wfs-getfeature", "small")), [])

    def test_page_of_zero_coordinates_fails_despite_valid_ids(self):
        def zero_page(payload):
            for feature in payload["features"]:
                feature["geometry"]["coordinates"] = [0, 0]

        tests = selected("pagination", "shallow")
        bad = sample("honua", "pagination", "shallow", zero_page)
        self.assertEqual(bad["point_ids"], list(range(101, 201)))
        samples = {"honua": [bad], "geoserver": [sample("geoserver", "pagination", "shallow")]}
        self.assertTrue(any(severity == "FAIL" and "ID 101" in note for severity, note in findings(samples, tests)))
        self.assertEqual({s for s, _ in findings(samples, tests, strict=False)}, {"WARN"})

        # A pinned run also catches identical corruption on both servers.
        with pinned_fixture("pagination", "shallow") as (tests, _):
            good = {server: [sample(server, "pagination", "shallow")] for server in SERVERS}
            both = {server: [sample(server, "pagination", "shallow", zero_page)] for server in SERVERS}
            self.assertEqual(findings(good, tests), [])
            self.assertTrue(findings(both, tests))
            del good["honua"][0]["point_fixture_sha256"]
            self.assertTrue(findings(good, tests))

    def test_changed_record_on_an_ordered_page_or_complete_set_fails(self):
        for suite, scenario, change in (
            ("pagination", "deep", lambda r: r["properties"].update(description="changed")),
            ("spatial-bbox", "small", lambda r: r["geometry"].update(coordinates=[139.7, 35.7])),
            ("wfs-getfeature", "medium", lambda r: r["geometry"].update(coordinates=[72.47, -5.46])),
            ("wfs-getfeature", "small", lambda r: r["properties"].update(updated_at="2024-01-02T00:00:01Z")),
        ):
            with self.subTest(suite=suite, scenario=scenario):
                bad = sample("honua", suite, scenario, lambda p, change=change: change(p["features"][-1]))
                samples = {"honua": [bad], "geoserver": [sample("geoserver", suite, scenario)]}
                result = findings(samples, selected(suite, scenario))
                self.assertTrue(any(f"attributes differ for ID {bad['point_ids'][-1]}" in note for _, note in result))

    def test_unpinned_truncated_results_compare_shared_ids(self):
        for suite in ("attribute-filter", "wfs-filtered"):
            with self.subTest(suite=suite):
                def replace_first(payload, suite=suite):
                    payload["features"][0] = row(250, "geoserver", suite)

                tests = selected(suite, "equality")
                samples = {"honua": [sample("honua", suite, "equality")],
                           "geoserver": [sample("geoserver", suite, "equality", replace_first)]}
                self.assertEqual(findings(samples, tests), [])
                samples["honua"] = [sample("honua", suite, "equality",
                                           lambda p: p["features"][0]["properties"].update(population=999))]
                self.assertTrue(findings(samples, tests))

    def test_disjoint_unordered_pages_check_each_row_against_sql(self):
        def equivalent(payload):
            feature = payload["features"][-1]
            feature["properties"].update(created_at="2023-12-31T19:00:00-05:00", updated_at="2024-01-02T00:00:00Z")
            feature["geometry"]["coordinates"][0] += 1e-12

        for suite in ("attribute-filter", "wfs-filtered"):
            with self.subTest(suite=suite), pinned_fixture(suite, "range") as (tests, _):
                honua = sample("honua", suite, "range", first=6)
                geo = sample("geoserver", suite, "range", equivalent, first=106)
                self.assertTrue(set(honua["point_ids"]).isdisjoint(geo["point_ids"]))
                samples = {"honua": [honua], "geoserver": [geo]}
                self.assertEqual(findings(samples, tests), [])
                for field, value in (("description", ""), ("population", 999), ("category", "road"),
                                     ("status", "inactive"), ("priority", 2), ("temperature", 26.51),
                                     ("country_code", "BR"), ("created_at", "2024-01-01T00:00:01Z"),
                                     ("updated_at", "2024-01-02T00:00:01Z")):
                    with self.subTest(field=field):
                        def corrupt(payload, field=field, value=value):
                            payload["features"][-1]["properties"][field] = value

                        bad = sample("geoserver", suite, "range", corrupt, first=106)
                        self.assertIsNone(bad["point_record_sha256_by_id"]["106"])
                        result = findings({**samples, "geoserver": [bad]}, tests)
                        self.assertTrue(any(s == "FAIL" and "ID 106" in note for s, note in result))

                # Even an otherwise valid receipt with a well-formed digest must replay against SQL.
                records = geo["point_record_sha256_by_id"]
                records["106"] = records["107"]
                self.assertTrue(any(s == "FAIL" and "ID 106" in note for s, note in findings(samples, tests)))

    @patch.dict(os.environ, GEOBENCH_POINT_FIXTURE_SHA256=shapes.SMALL)
    def test_replay_rejects_valid_base_records_transplanted_into_filtered_pages(self):
        def unfiltered(payload):
            for feature in payload["features"]:
                feature["properties"].update(category="road", temperature=35.01)
                feature["geometry"]["coordinates"] = [0, 0]

        # Sparse COPY index containing only the three sampled pages, including feature_54800...54899.
        rows = [b""] * 54_899
        for i in range(6, 106):
            rows[i - 1] = sql_row(i, "0.000000 0.000000", "road", "35.01")
        for suite, scenarios in shapes.POINT_COUNTS.items():
            if suite == "pagination":
                continue
            xy = "72.476990 -5.462423" if suite.startswith("wfs-") else "139.690000 35.690000"
            for i in (*range(106, 206), *range(54_800, 54_900)):
                rows[i - 1] = sql_row(i, xy)
            with patch.object(shapes, "point_fixture_rows", return_value=tuple(rows)):
                base = sample("honua", "wfs-getfeature", "base", unfiltered, first=6)
                self.assertIsNone(audit.point_sample_error({**base, "server": "honua"}, strict=True))
                for scenario, count in scenarios.items():
                    if scenario == "base" or count <= 100:
                        continue
                    with self.subTest(suite=suite, scenario=scenario):
                        first = 54_800 if scenario == "like" else 106
                        tests = selected(suite, scenario)
                        tests[suite]["point_query_env"] = {"GEOBENCH_POINT_FIXTURE_SHA256": shapes.SMALL}
                        samples = {server: [sample(server, suite, scenario, first=first)] for server in SERVERS}
                        self.assertEqual(findings(samples, tests), [])
                        probe = samples["honua"][0]
                        # A single foreign row beyond the ID sample must also fail.
                        last = probe["point_ids"][-1]
                        probe["point_ids"][-1] = 105
                        del probe["point_record_sha256_by_id"][str(last)]
                        probe["point_record_sha256_by_id"]["105"] = base["point_record_sha256_by_id"]["105"]
                        self.assertTrue(any("ID 105 outside" in note for _, note in findings(samples, tests)))
                        # Keep the target request, counts and schema. Only replace the row evidence on one arm.
                        for field in ("point_ids", "feature_id_sample", "point_record_sha256_by_id"):
                            probe[field] = base[field]
                        result = findings(samples, tests)
                        self.assertTrue(any(s == "FAIL" and "ID 6 outside" in note for s, note in result))
                        self.assertEqual({s for s, _ in findings(samples, tests, strict=False)}, {"WARN"})

    def test_pinned_bounds_and_range_are_inclusive_without_response_rounding_tolerance(self):
        for suite, scenario in (("wfs-getfeature", "large"), ("spatial-bbox", "medium"), ("concurrent", "bbox")):
            west, south, east, north = bounds = shapes.point_bounds(suite, scenario)
            for x, y, expected in ((west, south, True), (east, north, True),
                                   (west - 0.000001, north, False), (east, north + 0.000001, False)):
                with self.subTest(suite=suite, scenario=scenario, x=x, y=y):
                    record = sql_row(1, f"{x:.6f} {y:.6f}")
                    digest = shapes.point_fixture_digest((record,), 1, scenario, bounds)
                    self.assertEqual(digest is not None, expected)
        bounds = shapes.point_bounds("wfs-filtered", "range")
        for temperature in ("24.99", "25.00", "35.00", "35.01"):
            record = sql_row(1, "0 0", temperature=temperature)
            digest = shapes.point_fixture_digest((record,), 1, "range", bounds)
            self.assertEqual(digest is not None, temperature in ("25.00", "35.00"))

    def test_filter_replay_rejects_changed_property_or_coordinate_projection(self):
        for suite, query in (("attribute-filter", "properties=id"), ("wfs-filtered", "PROPERTYNAME=id"),
                             ("attribute-filter", "crs=EPSG:3857"), ("wfs-filtered", "SRSNAME=EPSG:3857")):
            with self.subTest(suite=suite, query=query):
                samples = {server: [sample(server, suite, "like")] for server in SERVERS}
                samples["honua"][0]["url"] += "&" + query
                result = findings(samples, selected(suite, "like"))
                self.assertTrue(any(s == "FAIL" and "request differs" in note for s, note in result))

    def test_only_replay_can_regenerate_missing_sql_and_must_verify_its_hash(self):
        with pinned_fixture("pagination", "shallow") as (tests, source):
            samples = {server: [sample(server, "pagination", "shallow")] for server in SERVERS}
            data = source.read_bytes()
            shapes.point_fixture_rows.cache_clear()
            source.write_bytes(data + b"-- changed\n")
            with self.assertRaisesRegex(ValueError, "pinned"):
                sample("honua", "pagination", "shallow")
            self.assertTrue(findings(samples, tests))

            source.unlink()
            with self.assertRaises(FileNotFoundError):
                sample("honua", "pagination", "shallow")

            def generate(sql, count):
                self.assertEqual(count, 100_000)
                sql.write_bytes(data)

            with patch.object(shapes.runpy, "run_path", return_value={"generate": generate}) as run:
                self.assertEqual(findings(samples, tests), [])
                run.assert_called_once_with(str(source.with_name("generate.py")))
            self.assertFalse(source.exists())
            shapes.point_fixture_rows.cache_clear()
            with patch.object(shapes.runpy, "run_path", return_value={"generate": lambda sql, n: sql.write_bytes(b"bad")}):
                self.assertTrue(findings(samples, tests))

    def test_missing_duplicate_or_failed_probes_never_pass_strict_replay(self):
        tests = selected("concurrent", "equality")
        good = {server: [sample(server, "concurrent", "equality")] for server in SERVERS}
        for samples in ({}, {"honua": good["honua"]}, {**good, "honua": []}, {**good, "honua": good["honua"] * 2},
                        *({**good, "honua": [dict(good["honua"][0], status=status)]} for status in ("error", 500, 204))):
            self.assertIn("FAIL", {severity for severity, _ in findings(samples, tests)})
            self.assertEqual({severity for severity, _ in findings(samples, tests, strict=False)}, {"WARN"})
        self.assertTrue(findings(good, tests, servers=("honua",)))
        self.assertTrue(findings(good, selected("concurrent", "equality", "bbox")))
        self.assertTrue(findings(good, {"concurrent": {}}))

    def test_same_bad_count_or_missing_evidence_on_both_servers_fails(self):
        tests = selected("wfs-getfeature", "small")
        for key, value in (("number_matched", 7), ("number_returned", True), ("total_features", 2),
                           ("total_features", "unknown"), ("feature_id_sample", ["bench_points.2"]),
                           ("feature_count", 0), ("first_feature_geometry_type", None),
                           ("first_feature_property_keys", []), ("point_ids", [2]), ("point_ids", None),
                           ("point_record_sha256_by_id", None), ("point_record_sha256_by_id", {}),
                           ("point_record_sha256_by_id", {"1": "x" * 64}),
                           ("point_record_sha256_by_id", {"2": "0" * 64})):
            with self.subTest(key=key):
                samples = {server: [{**sample(server, "wfs-getfeature", "small"), key: value}] for server in SERVERS}
                self.assertTrue(findings(samples, tests))

    def test_wrong_query_or_last_page_id_fails_even_if_prefix_and_counts_match(self):
        for scenario in ("shallow", "medium", "deep"):
            tests = selected("pagination", scenario)
            samples = {server: [sample(server, "pagination", scenario)] for server in SERVERS}
            probe = samples["honua"][0]
            ids = probe["point_ids"]
            ids[-2:] = ids[:-3:-1]
            self.assertTrue(findings(samples, tests))
            ids[-2:] = ids[:-3:-1]
            original = probe["url"]
            probe["url"] = original.replace("sortby=id", "sortby=category")
            self.assertTrue(findings(samples, tests))
            wrong = "medium" if scenario == "deep" else "deep"
            probe["url"] = shapes.point_request(server_config("honua"), "pagination", wrong)["url"]
            self.assertTrue(findings(samples, tests))

    def test_pagination_capture_and_replay_use_recorded_offsets_including_zero_and_tail(self):
        for scenario, raw, offset in (("shallow", "0", 0), ("medium", "00123", 123),
                                      ("deep", "99975", 99_975), ("deep", "100000", 100_000),
                                      ("medium", "", 10_000), ("shallow", None, 100)):
            with self.subTest(scenario=scenario, raw=raw):
                key = f"PAGINATION_{scenario.upper()}_OFFSET"
                controls = {key: raw}
                tests = selected("pagination", scenario)
                tests["pagination"]["point_query_env"] = controls
                samples = {server: [sample(server, "pagination", scenario, offset=offset)] for server in SERVERS}
                overrides = {"PAGINATION_SCENARIOS": scenario, **({key: raw} if raw is not None else {})}
                with patch.dict(os.environ, overrides, clear=True):
                    for server in SERVERS:
                        [probe] = shapes.point_requests(server_config(server), "pagination")
                        self.assertEqual(probe["url"], samples[server][0]["url"])
                with patch.dict(os.environ, {key: "4321"}):
                    self.assertEqual(findings(samples, tests), [])
                controls[key] = str(offset + 1)
                self.assertTrue(findings(samples, tests))
                controls[key] = raw
                if offset < 100_000:
                    samples["honua"][0]["point_ids"][-1] -= 1
                    self.assertTrue(findings(samples, tests))

    def test_invalid_pagination_environment_fails(self):
        tests = selected("pagination", "shallow")
        samples = {server: [sample(server, "pagination", "shallow")] for server in SERVERS}
        for raw in ("-1", "1.0", " 100", "+100", "9007199254740992", "１００"):
            with self.subTest(raw=raw):
                controls = {"PAGINATION_SHALLOW_OFFSET": raw}
                tests["pagination"]["point_query_env"] = controls
                with self.assertRaisesRegex(ValueError, "PAGINATION_SHALLOW_OFFSET"):
                    shapes.page_offset("shallow", controls)
                self.assertTrue(findings(samples, tests))

    def test_invalid_rows_after_first_sample_are_rejected(self):
        for suite, name, corrupt in (
            ("wfs-filtered", "range", lambda r: r["properties"].update(temperature=35.1)),
            ("attribute-filter", "equality", lambda r: r["properties"].update(category="road")),
            ("concurrent", "like", lambda r: r.update(row(42, "honua", "concurrent"))),
            ("wfs-getfeature", "small", lambda r: r["geometry"].update(coordinates=[72.47, -5.46])),
            ("wfs-getfeature", "medium", lambda r: r["geometry"].update(coordinates=[0, 0])),
            ("spatial-bbox", "large", lambda r: r["geometry"].update(type="LineString")),
            ("wfs-getfeature", "base", lambda r: r["properties"].pop("priority")),
            ("pagination", "medium", lambda r: r.update(id="bench_points.99999")),
            ("pagination", "deep", lambda r: r["properties"].update(id=True)),
        ):
            with self.subTest(suite=suite, name=name):
                bad = sample("honua", suite, name, lambda payload, corrupt=corrupt: corrupt(payload["features"][-1]))
                samples = {"honua": [bad], "geoserver": [sample("geoserver", suite, name)]}
                self.assertTrue(findings(samples, selected(suite, name)))
