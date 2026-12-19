import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import geoserver_logging

spec = importlib.util.spec_from_file_location("raster_pairs", SCRIPTS / "summarize-raster-pairs.py")
pairs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pairs)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def shape_audit(server, scenarios, window_mode):
    source = {"source_sha256": "b" * 64, "window": {"bbox": "0,0,2,2", "size": 2},
              "valid_pixels": 3, "endpoints": []}
    crops = {"small": ("-61.1,31.0,-61.0,31.1", 2), "medium": ("-61.1,26.1,-56.1,31.1", 100),
             "native256": ("-61.1,18.3,-48.3,31.1", 256)}
    source["aligned_windows"] = {}
    entries = []
    for name in scenarios:
        box, width = crops[name]
        west, south, east, north = box.split(",")
        url = (f"http://{server}/wcs?VERSION=1.0.0&CRS=EPSG:4326&BBOX={box}&WIDTH=256&HEIGHT=256&FORMAT=image/tiff"
               if server == "honua" else
               f"http://{server}/wcs?VERSION=2.0.1&SUBSET=Long({west},{east})&SUBSET=Lat({south},{north})"
               "&SCALESIZE=i(256),j(256)&FORMAT=image/tiff")
        scale = width * .05 / 256
        grid = [float(west), scale, 0, float(north), 0, -scale]
        band = {"dtype": "uint8", "sample_sha256": "a" * 64, "mask_sha256": "c" * 64}
        reference = {"status": "aligned", "bbox": box, "column": 2378, "row": 1178, "source_width": width,
                     "source_height": width, "output_size": 256, "transform": grid, "band": band, "valid_pixels": 65535}
        if name == "native256":
            source["native256"] = reference
        if window_mode == "aligned":
            source["aligned_windows"][name] = reference
        entry = {"suite": "wcs", "request": name, "protocol": "wcs", "family": "raster", "url": url,
                 "status": 200, "image_format": "tiff", "raster_header_valid": True, "window_mode": window_mode,
                 "dimensions": {"width": 256, "height": 256},
                 "decoded_pixels": {"status": "decoded", "bands": [{**band, "color": "gray", "nodata": 0,
                                                                    "invalid_pixels": 1}],
                                    "crs": "EPSG:4326", "transform": grid}}
        entries.append(entry)
        from raster_source_evidence import aligned_request_url
        source["endpoints"].append({"protocol": "wcs", "status": "verified",
                                    "url": aligned_request_url(entry, "0,0,2,2", 2, server)})
    return {"server": server, "entries": entries, "raster_source": source}


class RasterPairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_wrong_timeout_invalidates_pair(self):
        plan = self.pair(1)
        group, = pairs.summarize({"pairs": [plan], "timeout_seconds": 10}, self.root)["groups"]
        self.assertIn("wcs timeout is invalid or differs from manifest", group["pairs"][0]["issues"])
        self.assertIn("withheld", group["scenarios"]["wcs/small"])

    def pair(self, n, vus=1, profile="baseline", scenarios=("small", "medium"), h_latency=8, g_latency=16, window_mode="aligned"):
        order = ["honua", "geoserver"] if n % 2 else ["geoserver", "honua"]
        name = f"{profile}-{vus}-{n}"
        directory = self.root / name
        settings = {"vus": vus, "selected_scenarios": list(scenarios), "scenario_duration_seconds": 10,
                    "warmup_duration_seconds": 3, "cache_tier": "baseline", "window_mode": window_mode}
        meta = {"runs": 1, "tests": {"wcs": settings}, "servers": order, "audit_shapes": 1,
                "server_tuning": {"honua": {"max_concurrent_queries": 6, "max_connection_pool_size": 6,
                                          "adaptive_admission_enabled": False, "response_caching_enabled": False},
                                  "geoserver": {"max_connections": 6, "logging_profile": geoserver_logging.PROFILE}}}
        for stage in ("before", "after"):
            write(directory / f"geoserver-logging-{stage}.json", geoserver_logging.expected_logging())
        write(directory / "benchmark-metadata.json", meta)
        report = {"runs": 1, "valid": True, "invalid_runs": {}, "run_metadata": meta, "results": {}, "raster_delivery": []}
        for server in pairs.SERVERS:
            write(directory / f"system-cards/{server}.json", {})
            write(directory / f"{server}-response-shapes.json", shape_audit(server, scenarios, window_mode))
            run = f"{server}-wcs-run1.json"
            write(directory / run, {"metrics": {"http_reqs": {"count": 10}}})
            rps = n if server == "honua" else 1
            report["results"][server] = {"wcs": {s: {"p95": h_latency if server == "honua" else g_latency,
                                                     "waiting_p95_ms": 4.25, "receiving_p95_ms": 0,
                                                     "rps": rps, "error_rate_pct": 0} for s in scenarios}}
            for scenario in scenarios:
                report["raster_delivery"].append({"run": run, "scenario": scenario, "requests": rps * 10, "errors": 0,
                                                  "http_failures": 0, "delivered_body_bytes": 121 * 10 * rps,
                                                  "delivered_pixels": 256**2 * 10 * rps})
            service = {"image_id": "sha256:" + "1" * 64, "cpus": 4, "memory_bytes": 4294967296,
                       "configured_image": "example@sha256:" + "1" * 64}
            write(directory / f"{server}-runtime.json", {"services": {k: service for k in
                                                                      (server, "k6", f"postgis-{server}")},
                                                        "geobench_commit": "a" * 40, "geobench_dirty": False,
                                                        "dataset_sha256": "f" * 64})
            write(directory / f"diagnostics/{server}/wcs-run1-io.json", {
                "window": "whole k6 process including warmup and drain",
                "summary": {"status": "available", "block_size": 8192,
                            "database": {"blocks_hit": n * 33, "blocks_read": 4, "temp_files": 0, "temp_bytes": 0}}})
        write(directory / "report.json", report)
        return {"profile": profile, "vus": vus, "pair": n, "results_dir": name, "servers": order}

    def summarize(self, *plans):
        return pairs.summarize({"pairs": list(plans)}, self.root)["groups"]

    def change(self, plan, name, fn):
        path = self.root / plan["results_dir"] / name
        data = json.loads(path.read_text())
        fn(data)
        write(path, data)

    def test_logging_drift_invalidates_fairness_without_erasing_diagnostics(self):
        plan = self.pair(1)
        for stage in ("before", "after"):
            path = self.root / plan["results_dir"] / f"geoserver-logging-{stage}.json"
            original = path.read_text()
            for data in (None, '{"level":"DEFAULT_LOGGING",' + original[1:], original.replace("true", "1")):
                with self.subTest(stage=stage, data=data):
                    if data is None:
                        path.unlink()
                    else:
                        path.write_text(data)
                    group, = self.summarize(plan)
                    pair, = group["pairs"]
                    self.assertFalse(pair["fairness"]["passed"])
                    self.assertIn("logging", " ".join(pair["fairness"]["findings"]))
                    self.assertIn("withheld", group["scenarios"]["wcs/small"])
                    self.assertIn("arms", pair["scenarios"]["wcs/small"])
                    self.assertNotIn("logging", pair["provenance"]["geoserver"]["services"]["server"])
            path.write_text(original)

    def test_ambiguous_runtime_receipts_block_replay_and_paired_ratios(self):
        import full_suite

        plan = self.pair(1, scenarios=("small",))
        directory = self.root / plan["results_dir"]
        manifest = {"pairs": [plan], "scenarios": {"wcs": ["small"]}}
        for server in pairs.SERVERS:
            path = directory / f"{server}-runtime.json"
            original = path.read_text()
            for field, reason in (('"geobench_dirty":true', "duplicate"),
                                  ('"extra":{"value":NaN}', "non-finite"),
                                  ('"extra":1e500', "non-finite")):
                with self.subTest(server=server, field=field):
                    path.write_text("{" + field + "," + original[1:])
                    with self.assertRaisesRegex(ValueError, reason):
                        full_suite.raster_pair(directory, plan, set())
                    group, = pairs.summarize(manifest, self.root)["groups"]
                    self.assertIn(f"{reason} {path.name}", " ".join(group["pairs"][0]["issues"]))
                    row = group["scenarios"]["wcs/small"]
                    self.assertIn("withheld", row)
                    self.assertNotIn("honua_over_geoserver", row)
            path.write_text(original)

    def test_fresh_pairs_retain_dispersion_counts_images_and_whole_process_io(self):
        a, b, c = self.pair(1, h_latency=4, g_latency=8), self.pair(2, h_latency=18, g_latency=12), self.pair(3)
        group, = self.summarize(b, a, c)
        result = group["scenarios"]["wcs/small"]
        self.assertEqual([p["pair"] for p in group["pairs"]], [1, 2, 3])
        self.assertEqual(result["honua_over_geoserver"]["p95"], {"blocks": 3, "min": .5, "median": .5, "max": 1.5})
        self.assertEqual(result["arms"]["honua"]["requests"]["median"], 20)
        self.assertEqual(result["arms"]["honua"]["p95"]["median"], 8)
        self.assertEqual(result["arms"]["honua"]["delivered_body_bytes"]["max"], 3630)
        self.assertTrue(group["pairs"][0]["fairness"]["passed"])
        self.assertEqual(group["pairs"][0]["provenance"]["honua"]["raster_source_sha256"], "b" * 64)
        self.assertEqual(group["database_io"]["wcs"]["honua"]["database"]["blocks_hit"]["median"], 66)
        self.assertNotIn("database_io", result)

    def test_isolated_pairs_use_verified_generator_provenance_and_refuse_unproved_placements(self):
        plan = self.pair(1)
        config = {"mode": "ssh", "cpus": 8, "memory_bytes": 4294967296, "k6_image": "k6@sha256:" + "c" * 64,
                  "generator_host": "load", "sut_host": "sut.example"}
        manifest = {"pairs": [plan], "generator": config, "scenarios": {"wcs": ["small", "medium"]}}
        directory = self.root / plan["results_dir"]
        self.change(plan, "benchmark-metadata.json", lambda m: m.update(load_generator={"mode": "ssh"}))
        for server, port in (("honua", 8081), ("geoserver", 8082)):
            receipt = {**config, "endpoint": f"http://sut.example:{port}", "generator_boot_id": "g-boot",
                       "sut_boot_id": "s-boot", "generator_docker_id": "g-engine", "sut_docker_id": "s-engine",
                       "generator_engine_cpus": 12, "image_id": "sha256:" + "3" * 64,
                       "route_probe": {"passed": True, "verified_requests": 1, "server": server, "suite": "wcs"}}
            write(directory / f"generators/{server}-wcs-run1.json", receipt)

        def summarize():
            return pairs.summarize(manifest, self.root)["groups"][0]

        group = summarize()
        self.assertIn("honua_over_geoserver", group["scenarios"]["wcs/small"])
        for server in pairs.SERVERS:
            driver = group["pairs"][0]["provenance"][server]["services"]["driver"]
            self.assertEqual((driver["cpus"], driver["image_id"]), (8, "sha256:" + "3" * 64))
        path = directory / "generators/geoserver-wcs-run1.json"
        for field, value in (("cpus", 4), ("sut_docker_id", "g-engine"), ("route_probe", {}),
                             ("endpoint", "http://other:8082"), ("generator_docker_id", "unrelated"),
                             ("generator_engine_cpus", 4)):
            with self.subTest(field=field):
                write(path, {**receipt, field: value})
                self.assertIn("withheld", summarize()["scenarios"]["wcs/small"])
        path.unlink()
        self.assertIn("withheld", summarize()["scenarios"]["wcs/small"])
        write(path, receipt)
        del manifest["generator"]
        self.assertIn("withheld", summarize()["scenarios"]["wcs/small"])

    def test_real_report_is_eligible_when_k6_runs_are_valid(self):
        plan = self.pair(1, scenarios=("small",))
        self.change(plan, "benchmark-metadata.json", lambda m: m["tests"]["wcs"].update(scenario_duration_seconds=30))
        directory = self.root / plan["results_dir"]
        for server, count in (("honua", 1), ("geoserver", 10)):
            tag = "{bbox_size:small}"
            metrics = {
                "http_reqs": {"count": count}, "checks": {"value": 1}, "errors": {"value": 0},
                "http_req_failed": {"value": 0}, "http_req_duration": {"med": 12, "p(95)": 16, "p(99)": 18},
                "http_req_duration" + tag: {"med": 12, "p(95)": 16, "p(99)": 18},
                "http_req_waiting" + tag: {"p(95)": 15}, "http_req_receiving" + tag: {"p(95)": 0},
                "http_reqs" + tag: {"count": count}, "errors" + tag: {"passes": 0, "fails": count, "value": 0},
                "http_req_failed" + tag: {"passes": 0, "fails": count, "value": 0},
                "raster_response_body_bytes" + tag: {"count": 40 * count},
                "raster_output_pixels" + tag: {"count": count * 256**2},
            }
            write(directory / f"{server}-wcs-run1.json", {"metrics": metrics})
        subprocess.run([sys.executable, str(SCRIPTS / "generate-report.py"), "--results-dir", str(directory),
                        "--output", str(directory / "report.md"), "--runs", "1", "--servers", "honua,geoserver"],
                       check=True, capture_output=True, text=True)
        group, = self.summarize(plan)
        self.assertEqual(group["pairs"][0]["issues"], [])
        result = group["scenarios"]["wcs/small"]
        self.assertEqual(result["eligible_pairs"], 1, group["pairs"][0]["scenarios"])
        self.assertEqual(result["honua_over_geoserver"]["p95"]["median"], 1)
        self.assertAlmostEqual(result["arms"]["honua"]["rps"]["median"], 1 / 30)
        self.assertAlmostEqual(result["arms"]["honua"]["output_mpix_per_second"]["median"], 256**2 / 30e6)
        self.assertAlmostEqual(result["arms"]["honua"]["body_bytes_per_second"]["median"], 40 / 30)
        self.assertAlmostEqual(result["honua_over_geoserver"]["rps"]["median"], .1)

    def test_missing_time_to_first_byte_prevents_ranking_only_that_scenario(self):
        plan = self.pair(1)
        self.change(plan, "report.json", lambda r: r["results"]["honua"]["wcs"]["small"].pop("waiting_p95_ms"))
        group, = self.summarize(plan)
        self.assertIn("withheld", group["scenarios"]["wcs/small"])
        self.assertIn("honua_over_geoserver", group["scenarios"]["wcs/medium"])

    def test_off_load_sample_retains_moving_arm_metrics_and_withholds_ratios(self):
        plan = self.pair(1, window_mode="moving")
        group, = self.summarize(plan)
        result = group["scenarios"]["wcs/small"]
        self.assertEqual(result["audit_scopes"], ["off-load sample"])
        self.assertEqual(result["eligible_pairs"], 0)
        self.assertEqual(result["arms"]["honua"]["p95"]["median"], 8)
        self.assertNotIn("honua_over_geoserver", result)

    def test_fixed_native_control_can_qualify_in_a_moving_campaign(self):
        plan = self.pair(1, scenarios=("native256",), window_mode="moving")
        group, = self.summarize(plan)
        result = group["scenarios"]["wcs/native256"]
        self.assertEqual(result["audit_scopes"], ["fixed timed window"])
        self.assertIn("honua_over_geoserver", result)

    def test_aligned_workload_requires_corresponding_audit_and_manifest(self):
        plan = self.pair(1)
        self.change(plan, "geoserver-response-shapes.json", lambda a: a["entries"][0].pop("window_mode"))
        group, = self.summarize(plan)
        self.assertNotIn("honua_over_geoserver", group["scenarios"]["wcs/small"])
        self.assertEqual(group["scenarios"]["wcs/medium"]["audit_scopes"], ["fixed timed window"])
        self.assertIn("honua_over_geoserver", group["scenarios"]["wcs/medium"])
        group, = pairs.summarize({"pairs": [plan], "window_mode": "moving"}, self.root)["groups"]
        self.assertIn("wcs window mode is invalid or differs from manifest", group["pairs"][0]["issues"])

    def test_failure_mismatch_and_missing_scenario_are_scoped(self):
        a, b = self.pair(1), self.pair(2)
        def mutate(audit):
            audit["entries"][0]["decoded_pixels"]["bands"][0]["sample_sha256"] = "d" * 64
        self.change(a, "geoserver-response-shapes.json", mutate)
        group, = self.summarize(a, b)
        small = group["scenarios"]["wcs/small"]
        self.assertEqual(small["eligible_pairs"], 1)
        self.assertIn("withheld", small)
        self.assertEqual(small["arms"]["honua"]["p95"]["blocks"], 2)
        self.assertIn("honua_over_geoserver", group["scenarios"]["wcs/medium"])
        self.change(b, "report.json", lambda r: r["raster_delivery"][1].update(errors=1))
        self.change(a, "geoserver-response-shapes.json", lambda r: r["entries"].pop())
        group, = self.summarize(a, b)
        self.assertEqual(group["scenarios"]["wcs/medium"]["eligible_pairs"], 0)
        self.assertEqual(group["pairs"][1]["scenarios"]["wcs/medium"]["arms"]["honua"]["delivery"]["errors"], 1)

    def test_source_drift_missing_pair_and_reset_counter(self):
        a, b = self.pair(1), self.pair(2)
        self.change(b, "diagnostics/honua/wcs-run1-io.json", lambda r: r.update(summary={"status": "reset"}))
        group, = self.summarize(a, b)
        self.assertEqual(group["database_io"]["wcs"]["honua"], {"available_blocks": 1, "planned_blocks": 2})
        self.assertIn("honua_over_geoserver", group["scenarios"]["wcs/small"])
        for server in pairs.SERVERS:
            self.change(b, f"{server}-response-shapes.json", lambda r: r["raster_source"].update(source_sha256="e" * 64))
        group, = self.summarize(a, b)
        self.assertTrue(group["issues"])
        self.assertIn("withheld", group["scenarios"]["wcs/small"])
        group, = self.summarize(a, {**b, "results_dir": "never-ran"})
        self.assertEqual(group["scenarios"]["wcs/small"]["eligible_pairs"], 1)
        self.assertIn("withheld", group["scenarios"]["wcs/small"])

    def test_io_receipts_distinguish_measured_zero_from_missing_relation_stats(self):
        plan = self.pair(1)
        io = "diagnostics/honua/wcs-run1-io.json"
        directory = self.root / plan["results_dir"]
        self.assertIn("tables_unavailable", pairs.io_receipt(directory, "honua", "wcs"))
        for changed in ({}, {"honua.raster_data": {"toast_hit": 15, "toast_read": 0}}):
            self.change(plan, io, lambda r, changed=changed: r["summary"].update(changed_tables=changed))
            receipt = pairs.io_receipt(directory, "honua", "wcs")
            self.assertEqual(receipt["changed_tables"], changed)
            self.assertNotIn("tables_unavailable", receipt)

    def test_declared_source_server_order_and_workload_must_match_every_block(self):
        a = self.pair(1)
        manifest = {"pairs": [{**a, "servers": list(reversed(a["servers"]))}], "source_sha256": "c" * 64,
                    "scenarios": {"wcs": ["medium", "small"]}, "warmup_seconds": 5, "scenario_seconds": 11}
        group, = pairs.summarize(manifest, self.root)["groups"]
        self.assertTrue(all("withheld" in s for s in group["scenarios"].values()))
        reasons = group["pairs"][0]["issues"]
        self.assertIn("observed server order differs from manifest", reasons)
        self.assertIn("wcs selected scenarios differ from manifest", reasons)
        self.assertIn("wcs warmup_duration_seconds differs from manifest", reasons)
        self.assertIn("wcs scenario_duration_seconds differs from manifest", reasons)
        self.assertIn("honua raster source differs from manifest", reasons)
        self.assertIn("geoserver raster source differs from manifest", reasons)
        manifest["pairs"] = [{**a, "results_dir": "missing"}]
        group, = pairs.summarize(manifest, self.root)["groups"]
        self.assertEqual(group["scenarios"]["wcs/small"]["eligible_pairs"], 0)
        self.assertIn("withheld", group["scenarios"]["wcs/medium"])
        self.assertEqual(group["database_io"]["wcs"]["honua"]["available_blocks"], 0)

    def test_separate_profiles_and_vus_reject_duplicate_input(self):
        a = self.pair(1)
        b = self.pair(1, 2)
        c = self.pair(1, 1, "alternate-fixture")
        self.assertEqual(len(self.summarize(a, b, c)), 3)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.summarize(a, {**a, "pair": 2})

    def test_baseline_profile_rejects_adaptive_or_undocumented_cache_evidence(self):
        a = self.pair(1)
        self.change(a, "benchmark-metadata.json", lambda r: r["server_tuning"]["honua"].update(adaptive_admission_enabled=True))
        group, = self.summarize(a)
        self.assertIn("withheld", group["scenarios"]["wcs/small"])
        group, = self.summarize({**a, "profile": "adaptive"})
        self.assertIn("honua_over_geoserver", group["scenarios"]["wcs/small"])

    def test_budget_failure_and_stale_report(self):
        a = self.pair(1)
        self.change(a, "benchmark-metadata.json", lambda r: r["server_tuning"]["geoserver"].update(max_connections=4))
        group, = self.summarize(a)
        self.assertFalse(group["pairs"][0]["fairness"]["passed"])
        self.assertIn("withheld", group["scenarios"]["wcs/small"])
        self.change(a, "report.json", lambda r: r.update(runs=3, valid=False, invalid_runs={"honua-wcs-run1.json": ["k6 checks failed"]}))
        group, = self.summarize(a)
        self.assertIn("pair report is invalid", group["pairs"][0]["issues"])


if __name__ == "__main__":
    unittest.main()
