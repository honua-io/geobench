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
        self.assertEqual(row["shape_verdict"], "Comparable")
        self.assertEqual(row["arms"]["honua"], {"p95": 8, "rps": 1, "waiting_p95_ms": 12, "receiving_p95_ms": .5,
                                                "body_bytes_per_second": 121, "output_mpix_per_second": .065536,
                                                "requests": 10, "errors": 0, "http_failures": 0,
                                                "delivered_body_bytes": 1210, "delivered_pixels": 655360, "issue_count": 0})
        self.assertEqual(first["database_io"]["wcs"]["honua"]["changed_tables"],
                         {"honua.raster_data": {"heap_read": 1, "toast_hit": 912}})
        self.assertTrue(first["database_io"]["wcs"]["honua"]["absent_relation_counters_are_zero"])
        self.assertFalse(first["database_io"]["wcs"]["geoserver"]["relation_counters_available"])
        self.assertEqual(group["scenarios"]["wcs/native256"]["honua_over_geoserver"]["rps"]["median"], 1.5)
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
        self.assertNotIn("honua_over_geoserver", group["scenarios"]["wcs/small"])

    def test_container_failure_excludes_pair_and_retains_only_public_state(self):
        plan = self.fixture.pair(1)
        directory = self.fixture.root / plan["results_dir"]
        fixtures.write(directory / "diagnostics/geoserver/server-state.json",
                       {"status": "exited", "exit_code": 137, "oom_killed": True, "restart_count": 0, "error": "sensitive"})
        self.fixture.change(plan, "benchmark-metadata.json", lambda meta: meta["server_tuning"]["geoserver"].update(
            extra_java_opts="-Xms384m -Xmx1200m -XX:MaxDirectMemorySize=256m -XX:+UseG1GC -Dsensitive=1"))
        output = exporter.export(self.summary(plan))
        group, = output["groups"]
        pair, = group["pairs"]
        self.assertEqual(pair["server_state"]["geoserver"],
                         {"status": "exited", "exit_code": 137, "oom_killed": True, "restart_count": 0})
        self.assertTrue(group["scenarios"]["wcs/small"]["withheld"])
        config, = output["configurations"].values()
        self.assertEqual(config["server_tuning"]["geoserver"]["configured_jvm_resource_flags"],
                         ["-Xms384m", "-Xmx1200m", "-XX:MaxDirectMemorySize=256m", "-XX:+UseG1GC"])
        self.assertNotIn("sensitive", json.dumps(output))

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
