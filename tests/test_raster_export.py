import importlib.util
import json
import unittest

import test_raster_pairs as fixtures

spec = importlib.util.spec_from_file_location("raster_export", fixtures.SCRIPTS / "export-raster-evidence.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


class RasterExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.RasterPairTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def summary(self, *plans):
        return fixtures.pairs.summarize({"pairs": list(plans)}, self.fixture.root)

    def test_export_rejects_logging_overrides_even_with_stock_readback(self):
        summary = self.summary(self.fixture.pair(1), self.fixture.pair(2))
        pair = summary["groups"][0]["pairs"][-1]
        pair["server_tuning"]["geoserver"]["extra_java_opts"] = "-DRELINQUISH_LOG4J_CONTROL=true"
        with self.assertRaisesRegex(ValueError, "logging"):
            exporter.export(summary)

    def test_public_fields_preserve_gates_and_filter_local_details(self):
        first = self.fixture.pair(1, scenarios=("small", "native256"), window_mode="moving")
        second = self.fixture.pair(2, scenarios=("small", "native256"), window_mode="moving")
        for plan in (first, second):
            self.fixture.change(plan, "diagnostics/honua/wcs-run1-io.json", lambda r: r["summary"].update(
                changed_tables={"honua.raster_data": {**dict.fromkeys(exporter.RELATION_COUNTS, 0),
                                                      "heap_read": 1, "toast_hit": 912}}))
        summary = self.summary(first, second)
        pair = summary["groups"][0]["pairs"][0]
        pair["scenarios"]["wcs/native256"]["arms"]["honua"]["metrics"].update(waiting_p95_ms=12, receiving_p95_ms=.5)
        pair["results_dir"] = pair["server_tuning"]["geoserver"]["extra_java_opts"] = "/private/secret-host"
        pair["fairness"]["findings"] = ["/private/fairness-out"]
        pair["database_io"]["wcs"]["honua"]["window"] = exporter.REMOTE_WINDOW
        pair["provenance"]["honua"]["services"]["server"]["configured_image"] = "private-registry/secret-image"
        summary["manifest"]["env"] = "SECRET_VAR"
        public = exporter.export(summary)
        encoded = json.dumps(public)
        for token in ("private", "SECRET_VAR", "extra_java_opts", "findings", "results_dir"):
            self.assertNotIn(token, encoded)
        group, = public["groups"]
        first, second = group["pairs"]
        row = first["scenarios"]["wcs/native256"]
        self.assertEqual(len(public["configurations"]), 1)
        self.assertEqual(first["observed_server_order"], ["honua", "geoserver"])
        self.assertEqual(second["observed_server_order"], ["geoserver", "honua"])
        config = public["configurations"][first["configuration_sha256"]]
        self.assertEqual(config["provenance"]["honua"]["raster_source_sha256"], "b" * 64)
        self.assertEqual(config["provenance"]["geoserver"]["services"]["server"]["image_id"], "sha256:" + 64 * "1")
        self.assertEqual(config["provenance"]["geoserver"]["services"]["server"]["logging"],
                         fixtures.geoserver_logging.expected_logging())
        self.assertEqual(row["shape_verdict"], "Comparable")
        self.assertEqual(row["arms"]["honua"], {"p95": 8, "rps": 1, "waiting_p95_ms": 12, "receiving_p95_ms": .5,
                                                "checked_rasters_per_second": 1, "body_bytes_per_second": 121, "output_mpix_per_second": .065536,
                                                "requests": 10, "errors": 0, "http_failures": 0,
                                                "delivered_body_bytes": 1210, "delivered_pixels": 655360, "issue_count": 0})
        self.assertEqual(first["database_io"]["wcs"]["honua"]["changed_tables"],
                         {"honua.raster_data": {"heap_read": 1, "toast_hit": 912}})
        self.assertEqual(first["database_io"]["wcs"]["honua"]["window"], exporter.REMOTE_WINDOW)
        self.assertEqual(first["database_io"]["wcs"]["geoserver"]["window"], exporter.LOCAL_WINDOW)
        self.assertTrue(first["database_io"]["wcs"]["honua"]["absent_relation_counters_are_zero"])
        self.assertFalse(first["database_io"]["wcs"]["geoserver"]["relation_counters_available"])
        self.assertEqual(group["scenarios"]["wcs/native256"]["honua_over_geoserver"]["rps"]["median"], 1.5)
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
        self.assertNotIn("honua_over_geoserver", group["scenarios"]["wcs/small"])

    def test_only_completions_before_cutoff_contribute_to_rates(self):
        plan = self.fixture.pair(1, vus=16, scenarios=("small",))
        manifest = {"pairs": [plan], "separate_drain": True, "scenarios": {"wcs": ["small"]}}

        def settings(meta):
            meta["tests"]["wcs"].update(separate_drain=True, scenario_duration_seconds=30)

        def deliveries(report):
            settings(report["run_metadata"])
            for arm in report["raster_delivery"]:
                drain = 16 if arm["run"].startswith("honua-") else 0
                arm.update(requests=46, errors=0, delivered_body_bytes=46 * 121, delivered_pixels=46 * 256**2,
                           drained_requests=drain, drained_errors=0, drained_body_bytes=drain * 121,
                           drained_pixels=drain * 256**2)

        self.fixture.change(plan, "benchmark-metadata.json", settings)
        self.fixture.change(plan, "report.json", deliveries)
        summary = fixtures.pairs.summarize(manifest, self.fixture.root)
        group, = exporter.export(summary)["groups"]
        pair, = group["pairs"]
        arms = pair["scenarios"]["wcs/small"]["arms"]
        self.assertEqual(arms["honua"]["requests"], 46)
        self.assertEqual(arms["honua"]["drained_requests"], 16)
        self.assertEqual(arms["honua"]["rps"], 1)
        self.assertEqual(arms["honua"]["checked_rasters_per_second"], 1)
        self.assertEqual(arms["honua"]["body_bytes_per_second"], 121)
        self.assertEqual(arms["honua"]["output_mpix_per_second"], .065536)
        self.assertEqual(arms["geoserver"]["rps"], 46 / 30)
        row = group["scenarios"]["wcs/small"]
        self.assertEqual(row["arms"]["honua"]["drained_requests"]["median"], 16)
        self.assertAlmostEqual(row["honua_over_geoserver"]["rps"]["median"], 30 / 46)
        original = summary["groups"][0]["pairs"][0]["scenarios"]["wcs/small"]["arms"]["honua"]
        original["metrics"]["rps"] = 46 / 30
        with self.assertRaisesRegex(ValueError, "exact completion rates"):
            exporter.export(summary)

        unmarked = {k: v for k, v in manifest.items() if k != "separate_drain"}
        group, = fixtures.pairs.summarize(unmarked, self.fixture.root)["groups"]
        self.assertIn("drain accounting differs from manifest", group["pairs"][0]["issues"][0])
        self.assertIn("withheld", group["scenarios"]["wcs/small"])

        # An invalid response in drain disqualifies the pair even though
        # all 30 responses within the measured window passed validation.
        self.fixture.change(plan, "report.json", lambda r: r["raster_delivery"][0].update(
            errors=1, drained_errors=1, delivered_body_bytes=45 * 121, delivered_pixels=45 * 256**2,
            drained_body_bytes=15 * 121, drained_pixels=15 * 256**2))
        group, = exporter.export(fixtures.pairs.summarize(manifest, self.fixture.root))["groups"]
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
        arm = group["pairs"][0]["scenarios"]["wcs/small"]["arms"]["honua"]
        self.assertEqual(arm["checked_rasters_per_second"], 1)
        self.assertEqual(arm["drained_errors"], 1)

        for bad in ({"drained_requests": 17}, {"drained_requests": None}, {"drained_requests": True},
                    {"drained_errors": 2}, {"drained_pixels": 0}, {"drained_body_bytes": 99999}):
            self.fixture.change(plan, "report.json", deliveries)
            self.fixture.change(plan, "report.json", lambda r: r["raster_delivery"][0].update(bad))
            group, = fixtures.pairs.summarize(manifest, self.fixture.root)["groups"]
            self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
            self.assertIn("drain", group["pairs"][0]["issues"][0])

    def test_failed_product_counts_as_attempt_without_counting_as_checked_raster(self):
        plan = self.fixture.pair(1)
        self.fixture.change(plan, "report.json", lambda r: r["raster_delivery"][0].update(errors=2, http_failures=0))
        group, = exporter.export(self.summary(plan))["groups"]
        pair, = group["pairs"]
        arm = pair["scenarios"]["wcs/small"]["arms"]["honua"]
        self.assertEqual(arm["rps"], 1)
        self.assertEqual(arm["checked_rasters_per_second"], .8)
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])

    def test_unranked_failed_run_retains_only_matching_scenario_attempt_timing(self):
        plan = self.fixture.pair(1)
        self.fixture.change(plan, "report.json", lambda r: r["results"]["geoserver"].pop("wcs"))
        self.fixture.change(plan, "geoserver-wcs-run1.json", lambda r: r["metrics"].update({
            "http_reqs{bbox_size:small}": {"count": 10},
            "http_req_duration{bbox_size:small}": {"p(95)": 41},
            "http_req_waiting{bbox_size:small}": {"p(95)": 0},
            "http_req_receiving{bbox_size:small}": {"p(95)": -1},
            "http_reqs{bbox_size:medium}": {"count": 9},
            "http_req_duration{bbox_size:medium}": {"p(95)": 22},
            "http_req_duration{phase:warmup}": {"p(95)": 800},
        }))
        group, = exporter.export(self.summary(plan))["groups"]
        pair, = group["pairs"]
        small = pair["scenarios"]["wcs/small"]["arms"]["geoserver"]
        self.assertEqual(small["attempt_timing_ms"], {"duration_p95": 41, "waiting_p95": 0})
        self.assertNotIn("p95", small)
        self.assertNotIn("attempt_timing_ms", pair["scenarios"]["wcs/medium"]["arms"]["geoserver"])
        self.assertNotIn("honua_over_geoserver", group["scenarios"]["wcs/small"])

    def test_container_failure_excludes_pair_and_retains_only_public_state(self):
        plan = self.fixture.pair(1)
        directory = self.fixture.root / plan["results_dir"]
        fixtures.write(directory / "diagnostics/geoserver/server-state.json",
                       {"status": "exited", "exit_code": 137, "oom_killed": True, "restart_count": 0, "error": "sensitive"})
        self.fixture.change(plan, "benchmark-metadata.json", lambda meta: meta["server_tuning"]["geoserver"].update(
            extra_java_opts="-Xms384m -Xmx1200m -XX:MaxDirectMemorySize=256m -XX:+UseG1GC -Dsensitive=1"))
        self.fixture.change(plan, "geoserver-runtime.json", lambda runtime: runtime["services"]["geoserver"].update(
            glibc_allocator={"MALLOC_ARENA_MAX": 2, "MALLOC_TRIM_THRESHOLD_": 131072, "private": "sensitive"}))
        output = exporter.export(self.summary(plan))
        group, = output["groups"]
        pair, = group["pairs"]
        self.assertEqual(pair["server_state"]["geoserver"],
                         {"status": "exited", "exit_code": 137, "oom_killed": True, "restart_count": 0})
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
        config, = output["configurations"].values()
        self.assertEqual(config["server_tuning"]["geoserver"]["configured_jvm_resource_flags"],
                         ["-Xms384m", "-Xmx1200m", "-XX:MaxDirectMemorySize=256m", "-XX:+UseG1GC"])
        self.assertEqual(config["provenance"]["geoserver"]["services"]["server"]["glibc_allocator"],
                         {"MALLOC_ARENA_MAX": 2, "MALLOC_TRIM_THRESHOLD_": 131072})
        self.assertNotIn("sensitive", json.dumps(output))

    def test_only_verified_production_logging_is_exported(self):
        summary = self.summary(self.fixture.pair(1), self.fixture.pair(2))
        first, pair = summary["groups"][0]["pairs"]
        self.assertEqual(first["configuration_sha256"], pair["configuration_sha256"])
        service = pair["provenance"]["geoserver"]["services"]["server"]
        for value in (None, {**fixtures.geoserver_logging.expected_logging(), "location": "/private/secret"}):
            if value is None:
                service.pop("logging", None)
            else:
                service["logging"] = value
            with self.assertRaisesRegex(ValueError, "logging"):
                exporter.export(summary)

        service.pop("logging")
        pair["fairness"]["passed"] = False
        with self.assertRaisesRegex(ValueError, "logging"):
            exporter.export(summary)

    def test_unverified_logging_exposes_only_withheld_diagnostics(self):
        plan = self.fixture.pair(1)
        (self.fixture.root / plan["results_dir"] / "geoserver-logging-after.json").unlink()
        public = exporter.export(self.summary(plan))
        group, = public["groups"]
        pair, = group["pairs"]
        self.assertFalse(pair["fairness_passed"])
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
        config = public["configurations"][pair["configuration_sha256"]]
        self.assertNotIn("logging", config["provenance"]["geoserver"]["services"]["server"])

    def test_resource_samples_are_scoped_to_suite_and_container_lifetime(self):
        plan = self.fixture.pair(1)
        self.fixture.change(plan, "diagnostics/geoserver/wcs-run1-io.json", lambda r: r["summary"].update(
            {"from": "2026-12-06T09:11:10.500000+00:00", "to": "2026-12-06T09:11:18.500000+00:00"}))
        path = self.fixture.root / plan["results_dir"] / "diagnostics/geoserver/runtime-monitor.ndjson"

        def event(second, memory, io, db_container="database-1"):
            return json.dumps({"sampledAt": f"2026-12-06T09:11:{second}+00:00", "server": "geoserver",
                               "services": {"geoserver": "private-container", "postgis-geoserver": db_container},
                               "dockerStats": [{"Container": "private-container", "MemUsage": memory, "BlockIO": io},
                                               {"Container": db_container, "MemUsage": "100MiB / 4GiB", "BlockIO": "0B / 0B"}]})

        path.write_text("\n".join([event(10, "3GiB / 4GiB", "0B / 0B"), event(11, "1.5GiB / 4GiB", "1MB / 1kB"),
                                    "interrupted line", event(15, "2GiB / 4GiB", "4MB / 123kB", "database-2"),
                                    event(18, "0B / 0B", "0B / 0B"), event(19, "4GiB / 4GiB", "100MB / 10MB")]))
        pair, = exporter.export(self.summary(plan))["groups"][0]["pairs"]
        resources = pair["sampled_containers"]["wcs"]["geoserver"]
        self.assertEqual(resources["window_seconds"], 8)
        self.assertEqual(resources["server"], {"samples": 2, "first_offset_seconds": .5, "last_offset_seconds": 4.5,
                                               "sampled_peak_memory_bytes": 2 * 1024**3, "sampled_block_read_bytes": 3_000_000,
                                               "sampled_block_write_bytes": 122_000})
        self.assertEqual(resources["database"]["samples"], 3)
        self.assertNotIn("sampled_block_read_bytes", resources["database"])
        self.assertNotIn("private-container", json.dumps(pair))

    def test_old_rounded_summary_fails_instead_of_publishing_incorrect_rate(self):
        summary = self.summary(self.fixture.pair(1))
        arm = summary["groups"][0]["pairs"][0]["scenarios"]["wcs/small"]["arms"]["honua"]
        arm["delivery"]["requests"] = 1
        arm["metrics"]["rps"] = 0
        with self.assertRaisesRegex(ValueError, "exact completion rates"):
            exporter.export(summary)

    def test_missing_pair_with_local_diagnostic_path_is_withheld(self):
        plan = self.fixture.pair(1)
        missing = {**plan, "pair": 2, "results_dir": str(self.fixture.root / "private-missing")}
        group, = exporter.export(self.summary(plan, missing))["groups"]
        self.assertNotIn("private-missing", json.dumps(group))
        self.assertTrue(group["scenarios"]["wcs/medium"]["withheld"])
        self.assertEqual(group["pairs"][1]["database_io"], {})
        self.assertFalse(group["pairs"][1]["fairness_passed"])
