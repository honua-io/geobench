"""Publication matrix and its evidence gates."""

import contextlib
import io
import json
import math
import runpy
import shutil
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from plugin_fixture import plugin_receipt

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import feature_contract
import full_suite as suite
import full_suite_deployment
import full_suite_failures
import full_suite_plan
import full_suite_preflight
import full_suite_readiness as readiness
import geoserver_logging
import gsr_page_gap
import raster_product_checks as raster


class MatrixTest(unittest.TestCase):
    def setUp(self):
        self.plan = suite.inventory()
        self.jobs = {j["id"]: j for j in self.plan["jobs"]}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def save(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data))
        return path

    def test_replayed_metadata_rejects_ambiguous_or_nonfinite_values(self):
        path = self.root / "benchmark-metadata.json"
        for raw in ('{"runtime":{"image":"a","image":"b"}}', '[NaN]', '[-Infinity]', '[Infinity]', '[1e500]'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                path.write_text(raw)
                suite.load(path)
        path.write_text('{"honua":1.25,"geoserver":1.25e-3}')
        self.assertEqual(suite.load(path), {"honua": 1.25, "geoserver": 0.00125})

    def test_non_map_logs_are_sealed_except_on_the_retained_base_pin(self):
        name = "honua-pagination-run1.json"
        log = (self.root / name).with_suffix(".log")
        log.write_text("k6 output")
        runtime = {"geobench_dirty": False, "geobench_commit": "a" * 40}
        self.save("honua-runtime.json", runtime)

        def verify(receipt, track="pagination"):
            suite.check_benchmark_log(self.root, "honua", track, name, receipt)

        with self.assertRaisesRegex(ValueError, "missing log_sha256"):
            verify({})
        receipt = {"log_sha256": suite.sha256(log)}
        verify(receipt)
        log.write_text("truncated")
        with self.assertRaisesRegex(ValueError, "changed k6 log"):
            verify(receipt)
        runtime["geobench_commit"] = "c28461be9b5ad3a3949722553d3f72b5bee139ad"
        self.save("honua-runtime.json", runtime)
        verify({})
        with self.assertRaisesRegex(ValueError, "changed k6 log"):
            verify(receipt)
        with self.assertRaisesRegex(ValueError, "missing log_sha256"):
            verify({}, "wms-getmap")
        self.save("honua-runtime.json", {**runtime, "geobench_dirty": True})
        with self.assertRaisesRegex(ValueError, "missing log_sha256"):
            verify({})

    def test_query_windows_must_be_independent_of_each_other_and_the_controls(self):
        controls = []
        for server in suite.SERVERS:
            receipt = {}
            for group in suite.paired_features.GROUPS:
                controls.append(feature_contract.fingerprint([server, group]))
                receipt[group] = [{"sha256": controls[-1]}]
            self.save(f"calibration-{server}.json", receipt)
        observed = feature_contract.fingerprint("observer")
        self.save("observer-honua-report.json", {"attempts": [
            {"artifact_sha256": {"obs/bbox-warmup.jsonl": observed}}]})
        attempts = []
        for repetition in (1, 2):
            for server in suite.SERVERS:
                prefix = f"pair{repetition}-{server}"
                files = {f"{prefix}/bbox-{phase}.jsonl": feature_contract.fingerprint([prefix, phase])
                         for phase in ("warmup", "measurement")}
                attempts.append({"id": prefix, "artifact_sha256": files})

        target = attempts[-1]
        name = f"{target['id']}/bbox-measurement.jsonl"
        original = target["artifact_sha256"][name]
        for protocol in ("ogc", "gsr"):
            manifest = {"protocol": protocol, "scenarios": ["bbox"]}
            target["artifact_sha256"][name] = original
            suite.check_query_streams(self.root, manifest, attempts)
            for digest in (None, observed, *controls, *attempts[0]["artifact_sha256"].values(),
                           *attempts[1]["artifact_sha256"].values()):
                with self.subTest(protocol=protocol, digest=digest):
                    target["artifact_sha256"][name] = digest
                    with self.assertRaisesRegex(ValueError, f"missing or reused {protocol.upper()}"):
                        suite.check_query_streams(self.root, manifest, attempts)

    def test_query_runtime_rejects_resealed_drift_in_each_role_and_database(self):
        images = {role: {"id": f"sha256:{i:064x}"} for i, role in
                  enumerate((*suite.SERVERS, "postgis", "k6"), 1)}
        images["honua"]["labels"] = {"honua.runtime.compilation": "native-aot",
                                     "org.opencontainers.image.revision": "a" * 40}
        manifest = {"images": images, "dataset_sha256": "1" * 64, "generator_budget": feature_contract.generator_budget(8),
                    "host_identity": {"docker_engine": "engine"}, "corpus_key": "v1", "effective_compose": {}}
        self.save("generator-probe.json", {"k6_image_id": images["k6"]["id"], "docker_cpus": 8})
        database = {"analyzed": True, "rows": 100000, "settings": {"track_activity_query_size": "16384"}}
        attempts = []

        def seal(attempt, name, obj):
            relative = f"{attempt['id']}/{name}"
            attempt["artifact_sha256"][relative] = suite.sha256(self.save(relative, obj))

        for server in suite.SERVERS:
            attempt = {"id": f"pair1-{server}", "server": server, "repetition": 1, "cleaned": True,
                       "artifact_sha256": {}, "database_fingerprint": feature_contract.fingerprint(database)}
            (self.root / attempt["id"]).mkdir()
            services = {}
            manifest["effective_compose"][server] = {"services": services}
            runtime = {"docker_engine": "engine"}
            for name, role in ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6")):
                budget = manifest["generator_budget"] if name == "k6" else feature_contract.BUDGET
                services[name] = {}
                runtime[name] = {"cpus": budget["cpus"], "memory": budget["memory_bytes"],
                                 "image": images[role]["id"], "container": feature_contract.fingerprint([server, name])}
            if server == "honua":
                runtime[server]["coreclr_mapped"] = False
            seal(attempt, "runtime.json", runtime)
            seal(attempt, "database.json", database)
            attempts.append(attempt)

        def verify(protocol="ogc"):
            suite.check_query_runtime(self.root, dict(manifest, protocol=protocol), attempts)

        verify()
        verify("gsr")
        honua = next(a for a in attempts if a["server"] == "honua")
        original = suite.load(self.root / honua["id"] / "runtime.json")
        geoserver = suite.load(self.root / "pair1-geoserver/runtime.json")
        seal(honua, "runtime.json", {key: value for key, value in original.items() if key != "postgis-honua"})
        with self.assertRaisesRegex(ValueError, "missing GSR runtime: postgis-honua"):
            verify("gsr")
        for role, field, value in (("honua", "coreclr_mapped", True), ("honua", "image", images["geoserver"]["id"]),
                                   ("postgis-honua", "image", images["honua"]["id"]), ("postgis-honua", "cpus", 8),
                                   ("postgis-honua", "container", geoserver["postgis-geoserver"]["container"]),
                                   ("postgis-honua", "memory", 1), ("postgis-honua", "cpuset", "1"),
                                   ("k6", "cpus", 4), ("k6", "container", original["honua"]["container"])):
            seal(honua, "runtime.json", {**original, role: {**original[role], field: value}})
            for protocol in ("ogc", "gsr"):
                with self.subTest(protocol=protocol, role=role, field=field), self.assertRaises(ValueError):
                    verify(protocol)
        seal(honua, "runtime.json", original)
        changed = {**database, "rows": 99999}
        seal(honua, "database.json", changed)
        with self.assertRaisesRegex(ValueError, "database receipt"):
            verify()
        honua["database_fingerprint"] = feature_contract.fingerprint(changed)
        with self.assertRaisesRegex(ValueError, "100K"):
            verify()

    def test_benchmark_requires_the_declared_pool_minimum_on_both_servers(self):
        for server, field in (("honua", "min_connection_pool_size"), ("geoserver", "min_connections")):
            tuning = {"honua": {"number_matched_policy": "Exact", "wfs_number_matched_policy": "Exact", "max_concurrent_queries": 6,
                               "max_connection_pool_size": 6, "min_connection_pool_size": 3,
                               "adaptive_admission_enabled": False, "response_caching_enabled": False,
                               "reuse_table_totals": False},
                      "geoserver": {"max_connections": 6, "min_connections": 3}}
            tuning[server][field] = 1
            self.save("benchmark-metadata.json", {"runs": 1, "audit_shapes": 1, "servers": suite.SERVERS,
                                                 "server_tuning": tuning, "tests": ["pagination"]})
            with self.subTest(server=server), self.assertRaisesRegex(ValueError, field):
                suite.benchmark(self.root, self.jobs)

    def test_patched_runs_require_the_recorded_base_and_exact_snapshot(self):
        prefix = "example-v1"
        archive = self.root / f"{prefix}-tools.tar.gz"
        archive.write_bytes(b"captured files")
        digest = suite.sha256(archive)
        snapshot = {"base_commit": "a" * 40, "tools_sha256": digest}
        receipt = {"geobench_commit": "a" * 40, "geobench_dirty": True}
        with patch.dict(suite.PLAN["benchmark"]["harness_snapshots"], {prefix: snapshot}):
            for label in ("calibration-4cpu-2", "benchmark-8cpu-5"):
                directory = self.root / f"{prefix}-{label}"
                self.assertEqual(full_suite_deployment.benchmark_snapshot(directory, receipt), digest)
            for key, value in (("geobench_commit", "b" * 40), ("geobench_dirty", False)):
                with self.assertRaisesRegex(ValueError, "patch state"):
                    full_suite_deployment.benchmark_snapshot(directory, {**receipt, key: value})
            with self.assertRaisesRegex(ValueError, "unrecorded"):
                full_suite_deployment.benchmark_snapshot(self.root / "other-benchmark-8cpu-1", receipt)
            archive.write_bytes(b"other files")
            with self.assertRaisesRegex(ValueError, "snapshot"):
                full_suite_deployment.benchmark_snapshot(directory, receipt)
            archive.unlink()
            with self.assertRaisesRegex(ValueError, "snapshot"):
                full_suite_deployment.benchmark_snapshot(directory, receipt)

    def benchmark_metadata(self, *, gsr=False):
        images = {key: "sha256:" + str(i) * 64 for i, key in enumerate((*suite.SERVERS, "postgis", "k6"))}
        metadata = {"tests": {"pagination": {}}, "server_images": images,
                    "server_tuning": {"geoserver": {"gsr_enabled": gsr, "logging_profile": geoserver_logging.PROFILE}},
                    "load_generator": {"cpus": 4, "generator_boot_id": "original"}}
        for server in suite.SERVERS:
            services = {key: {"configured_image": images[kind], "image_id": images[kind]}
                        for key, kind in ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6"))}
            if server == "geoserver":
                plugins = plugin_receipt("3.0.3-SNAPSHOT", gsr=True) if gsr else plugin_receipt()
                services[server]["jar_sha256"] = plugins["sha256"]
                for stage in ("before", "after"):
                    self.save(f"geoserver-logging-{stage}.json", geoserver_logging.expected_logging())
            self.save(f"{server}-runtime.json", {"geobench_dirty": False, "geobench_commit": "a" * 40,
                                               "dataset_sha256": "b" * 64, "services": services})
        return metadata

    def test_standard_and_geotiff_require_both_verified_logging_receipts(self):
        metadata = self.benchmark_metadata()
        self.save("benchmark-metadata.json", {**metadata, "servers": suite.SERVERS})
        identity = suite.benchmark_identity(self.root, metadata)
        service = identity["services"][suite.SERVERS.index("geoserver")]["geoserver"]
        self.assertEqual(service["logging"], geoserver_logging.expected_logging())
        metadata["server_tuning"]["geoserver"]["logging_profile"] = "unknown"
        with self.assertRaisesRegex(ValueError, "logging"):
            suite.benchmark_identity(self.root, metadata)
        metadata["server_tuning"]["geoserver"]["logging_profile"] = geoserver_logging.PROFILE
        for stage in ("before", "after"):
            path = self.root / f"geoserver-logging-{stage}.json"
            for data in (None, {**geoserver_logging.expected_logging(), "stdOutLogging": 1}):
                if data is None:
                    path.unlink()
                else:
                    self.save(path, data)
                with self.subTest(stage=stage, data=data):
                    with self.assertRaisesRegex(ValueError, "logging"):
                        suite.benchmark_identity(self.root, metadata)
                    with self.assertRaisesRegex(ValueError, "logging"):
                        suite.raster_pair(self.root, {"servers": suite.SERVERS}, set())
            self.save(path, geoserver_logging.expected_logging())

    def test_standard_inventory_must_match_calibrated_jars_regardless_of_find_order(self):
        metadata = self.benchmark_metadata()
        calibration = {"pagination": suite.benchmark_identity(self.root, metadata)}
        self.save("benchmark-metadata.json", metadata)
        path = self.root / "geoserver-runtime.json"
        runtime = suite.load(path)
        service = runtime["services"]["geoserver"]
        jars = service["jar_sha256"]
        service["jar_sha256"] = jars[::-1]
        self.save(path, runtime)
        suite.check_benchmark_deployments([self.root], calibration)
        service["jar_sha256"] = [*jars[:-1], "f" * 64 + jars[-1][64:]]
        self.save(path, runtime)
        with self.assertRaisesRegex(ValueError, "deployment differs"):
            suite.check_benchmark_deployments([self.root], calibration)
        del service["jar_sha256"]
        self.save(path, runtime)
        with self.assertRaisesRegex(ValueError, "Missing GeoServer JAR inventory"):
            suite.benchmark_identity(self.root, metadata)
        service["jar_sha256"] = plugin_receipt("3.0.3")["sha256"]
        self.save(path, runtime)
        with self.assertRaisesRegex(ValueError, "JAR manifest differs"):
            suite.benchmark_identity(self.root, metadata)

    def test_standard_results_must_match_the_calibrated_deployment(self):
        metadata = self.benchmark_metadata()
        images = metadata["server_images"]
        calibration = {"pagination": suite.benchmark_identity(self.root, metadata)}
        metadata["load_generator"]["cpus"] = 8
        self.save("benchmark-metadata.json", metadata)
        suite.check_benchmark_deployments([self.root], calibration)
        path = self.root / "geoserver-runtime.json"
        original = suite.load(path)
        for key, value in (("geobench_dirty", True), ("dataset_sha256", "1" * 64), ("geobench_commit", "2" * 40)):
            self.save(path, {**original, key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                suite.check_benchmark_deployments([self.root], calibration)
        service = original["services"]["geoserver"]
        service["image_id"] = "sha256:" + "3" * 64
        self.save(path, original)
        with self.assertRaisesRegex(ValueError, "runtime image"):
            suite.check_benchmark_deployments([self.root], calibration)
        images["geoserver"] = service["configured_image"] = service["image_id"]
        self.save(path, original)
        self.save("benchmark-metadata.json", metadata)
        with self.assertRaisesRegex(ValueError, "deployment differs"):
            suite.check_benchmark_deployments([self.root], calibration)

    def test_filtered_wms_requires_matching_cql_audit_urls(self):
        for key, job in self.jobs.items():
            expected = "cql" if key == "benchmark-wms-filtered" else None
            self.assertEqual(job["env"].get("WMS_FILTERED_ENCODING"), expected)
        for server, route, layer in (("honua", "/ogc/services/default/wms", "default:bench_points"),
                                     ("geoserver", "/geoserver/wms", "geobench:bench_points")):
            rows = []
            for scenario, (bbox, predicate) in suite.WMS_CQL.items():
                query = urlencode({"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "LAYERS": layer,
                                   "STYLES": "", "CRS": "CRS:84", "BBOX": bbox, "WIDTH": 256, "HEIGHT": 256,
                                   "FORMAT": "image/png", "TRANSPARENT": "true", "CQL_FILTER": predicate})
                rows.append({"suite": "wms-filtered", "request": scenario, "url": f"http://localhost{route}?{query}"})
            name = f"{server}-response-shapes.json"
            self.save(name, {"entries": rows})
            meta = {"filter_encoding": "cql"}
            suite.check_filtered_wms(self.root, server, meta)
            with self.assertRaises(ValueError):
                suite.check_filtered_wms(self.root, server, {"filter_encoding": "xml"})
            for bad in (rows[:-1], rows + [rows[0]]):
                self.save(name, {"entries": bad})
                with self.assertRaisesRegex(ValueError, "WMS filter audit"):
                    suite.check_filtered_wms(self.root, server, meta)
            for old, new in (("CQL_FILTER", "FILTER"), ("park", "city"), ("24.9689", "23.9689"),
                             ("548", "578"), ("&WIDTH=256", "&WIDTH=256&WIDTH=100"), ("bench_points", "parcels")):
                bad = [r | {"url": r["url"].replace(old, new)} for r in rows]
                self.save(name, {"entries": bad})
                with self.subTest(old=old, server=server), self.assertRaisesRegex(ValueError, "filtered WMS"):
                    suite.check_filtered_wms(self.root, server, meta)

    def test_v2_ogc_requires_post_load_maintenance_evidence(self):
        (self.root / "pair").mkdir()
        data = {"statement": "VACUUM (ANALYZE) public.bench_admin_boundaries, public.bench_parcels, public.bench_roads",
                "index": "CREATE INDEX idx_bench_parcels_category_id ON public.bench_parcels USING btree (category, id)",
                "workers": [2, 0, 0, 0], "ready": True, "vacuum_seconds": 30.1, "wait_seconds": 3.1}
        name = "pair/post-load.json"
        receipt = self.save(name, data)
        attempt = {"id": "pair", "artifact_sha256": {name: suite.sha256(receipt)}}
        suite.check_v2_ogc_statistics(self.root, attempt)
        for change in ({"ready": False}, {"statement": "ANALYZE public.bench_parcels"},
                       {"index": None}, {"index": data["index"].replace("category, id", "id, category")},
                       {"workers": [0, 1, 0]}, {"wait_seconds": 301}):
            with self.subTest(change=change):
                self.save(name, data | change)
                attempt["artifact_sha256"][name] = suite.sha256(receipt)
                with self.assertRaisesRegex(ValueError, "post-load"):
                    suite.check_v2_ogc_statistics(self.root, attempt)
        self.save(name, data)
        with self.assertRaisesRegex(ValueError, "altered"):
            suite.check_v2_ogc_statistics(self.root, attempt)

    def test_v2_ogc_equal_shared_memory_under_original_database_limits(self):
        manifest = {"effective_compose": {
            server: {"services": {f"postgis-{server}": {
                "shm_size": 1024 ** 3,
                "deploy": {"resources": {"limits": {"cpus": "4", "memory": "4294967296"}}},
            }}} for server in suite.SERVERS
        }}
        full_suite_plan.check_v2_ogc_databases(manifest)
        for server in suite.SERVERS:
            service = manifest["effective_compose"][server]["services"][f"postgis-{server}"]
            with patch.dict(service, shm_size=64 * 1024 ** 2), self.assertRaises(ValueError):
                full_suite_plan.check_v2_ogc_databases(manifest)
            with patch.dict(service["deploy"]["resources"]["limits"], memory="8589934592"), self.assertRaises(ValueError):
                full_suite_plan.check_v2_ogc_databases(manifest)

    def test_inventory_matches_all_known_tracks_and_counts(self):
        self.assertEqual(self.plan["cells"], 188)
        self.assertEqual(self.plan["measurements"], 1940)
        self.assertEqual(len(self.jobs), len(self.plan["jobs"]))
        for runner, expected in {"benchmark": 52, "feature": 73, "raster": 33, "wms_replay": 30}.items():
            self.assertEqual(sum(len(j["scenarios"]) for j in self.jobs.values() if j["runner"] == runner),
                             expected)
        for key in ("feature-ogc", "feature-gsr", "feature-ogc-v2", "feature-gsr-v2", "feature-wms"):
            job = self.jobs[key]
            self.assertEqual(next(iter(job["scenarios"])), "mixed:vus:10")
            self.assertEqual("--corpus" in job["argv"], key.endswith("-v2"))
            self.assertEqual(set(job["scenarios"].values()), set(feature_contract.CONCURRENCY))
        for job in self.jobs.values():
            self.assertTrue(job["argv"] and job["scenarios"])
            self.assertIn("<generator-host>", list(job["env"].values()) + job["argv"])
        for key in ("wms-moving", "wms-fixed", "raster"):
            self.assertEqual(set(self.jobs[key]["scenarios"].values()), {1, 4, 16})
        for source in ("wcs/source16/vu16", "wcs/source384/vu1", "cog-export/hd512/vu4"):
            self.assertIn(source, self.jobs["raster"]["scenarios"])
        with (patch.dict(suite.PLAN["benchmark"]["tracks"], {"wmts": ["z0"]}),
              self.assertRaisesRegex(ValueError, "wmts")):
            suite.inventory()

    def test_rebuild_concurrent_requires_every_sub_workload(self):
        scenarios = self.jobs["benchmark-concurrent"]["scenarios"]
        mix = suite.PLAN["benchmark"]["mix"]
        entry = {"cache_tier": "baseline", "scenario_duration_seconds": 120, "warmup_duration_seconds": 60,
                 "concurrent_levels": list(scenarios), "concurrent_workloads": list(mix),
                 "concurrent_workload_profile": "canonical_mixed", "concurrent_mix": mix}
        rows = {s: {"rps": 30, "p95": 1} for s in scenarios}
        with self.assertRaisesRegex(ValueError, "scenario set"):
            suite.check_scenarios("concurrent", entry, rows, scenarios)
        rows.update({f"workload:{vu}:{m}": {"rps": 1, "p95": 1} for vu in scenarios for m in mix})
        suite.check_scenarios("concurrent", entry, rows, scenarios)
        for bad in ({"rps": 0}, {"p95": float("nan")}, {"error_rate_pct": 0.01}):
            with self.assertRaisesRegex(ValueError, "invalid metrics"):
                suite.check_scenarios("concurrent", entry, {**rows, "1": {**rows["1"], **bad}}, scenarios)

    def test_schedule_requires_graceful_stop_after_warmup_and_each_prior_scenario(self):
        with patch.dict(suite.PLAN["benchmark"], {"warmup": 3, "measurement": 5}):
            for seconds in (108.013, 137.25):
                suite.check_schedule({"metrics": {"http_reqs": {"count": 100, "rate": 100 / seconds}}}, range(3))
            for seconds in (18, 48, 78, 141):
                with self.assertRaisesRegex(ValueError, "isolated schedule"):
                    suite.check_schedule({"metrics": {"http_reqs": {"count": 100, "rate": 100 / seconds}}}, range(3))
            with self.assertRaisesRegex(ValueError, "counter"):
                suite.check_schedule({"metrics": {"http_reqs": {"count": 100, "rate": 0}}}, range(3))

    def test_generator_peak_and_sampling_span_rebuilt(self):
        samples = [{"elapsed_seconds": t, "cpu_percent": 10, "memory_percent": 11} for t in (2, 21, 40)]
        usage = {"samples": samples, "peak_cpu_percent": 10, "peak_memory_percent": 11, "saturated": False}
        suite.check_usage(usage, 42)
        for edits in ({"samples": samples[::2]}, {"samples": samples[:1]}, {"peak_memory_percent": 8},
                      {"samples": samples[::-1]}, {"saturated": True}):
            with self.assertRaises(ValueError):
                suite.check_usage({**usage, **edits}, 42)
        samples[0]["cpu_percent"] = usage["peak_cpu_percent"] = 90
        with self.assertRaises(ValueError):
            suite.check_usage(usage, 42)

    def test_repetition_and_server_order(self):
        name = "benchmark-concurrent"
        runs = [(order, {name: [f"{i}a", f"{i}b"]}) for i, order in enumerate(self.jobs[name]["orders"])]
        with patch.object(suite, "benchmark", side_effect=runs):
            self.assertEqual(suite.benchmark_series(range(5), self.jobs), ({name}, {}, {}))
        for invalid in (runs[:4], [runs[1], runs[0], *runs[2:]], [*runs[:4], runs[0]]):
            with patch.object(suite, "benchmark", side_effect=invalid), self.assertRaises(ValueError):
                suite.benchmark_series(range(len(invalid)), self.jobs)

    def test_standard_maps_withhold_only_the_mismatched_cell_across_pairs(self):
        job = "benchmark-wms-filtered"
        blank = suite.point_map_evidence.PixelEvidence(True, 0, 0)
        drawn = suite.point_map_evidence.PixelEvidence(True, 1, 1)

        def replay(i, jobs, *, findings):
            findings.map_samples[job] = {
                "honua": {"like": {0: blank}, "range": {0: drawn}},
                "geoserver": {"like": {0: drawn if i in (1, 4) else blank}, "range": {0: drawn}},
            }
            return jobs[job]["orders"][i], {job: [f"{i}a", f"{i}b"]}

        with patch.object(suite, "benchmark", side_effect=replay):
            measured, withheld, _ = suite.benchmark_series(range(5), self.jobs)
        self.assertEqual(measured, {job})
        self.assertEqual(list(withheld), [f"{job}/like"])
        self.assertEqual([reason.split(":")[0] for reason in withheld[f"{job}/like"]], ["pair 2", "pair 5"])

    def test_sustained_maps_withhold_only_the_mismatched_cell(self):
        job = self.jobs["feature-wms"]
        manifest = {"protocol": "wms", "corpus_key": "raster", "order": [suite.SERVERS],
                    "calibration": dict.fromkeys(("observer_off", "observer_on", "isolated_generator"), [])}
        self.save("attempts.json", [{"id": f"pair1-{server}", "server": server, "repetition": 1,
                                     "artifact_sha256": {},
                                     "rows": {s: {"vus": n} for s, n in job["scenarios"].items()}}
                                    for server in suite.SERVERS])
        report = {"publishable": True, "publication_failures": []}
        self.save("report.json", report)
        failures = {"wms-getmap-small": ["pair 1: wms-getmap-small: different symbol coverage"]}
        with (patch.object(suite, "feature_plan", return_value=manifest),
              patch.object(suite.paired_features, "verify_calibrations"),
              patch.object(suite.paired_features, "verify_attempts"),
              patch.object(suite.point_map_evidence, "sustained", return_value=failures),
              patch.object(suite.feature_evidence, "report", return_value=report)):
            invalid = {}
            self.assertEqual(suite.feature(self.root, self.jobs, invalid_measurements=invalid), "feature-wms")
            self.assertEqual(invalid, {"feature-wms/wms-getmap-small": failures["wms-getmap-small"]})
            with self.assertRaisesRegex(ValueError, "point map"):
                suite.feature(self.root, self.jobs)

    def test_calibration_rejects_partial_duplicate_unstable_and_false_positive(self):
        rows = [{"id": k, "eligible": True, "rps_delta_pct": -5, "p95_delta_pct": 5} for k in suite.SERVERS]

        def check(data):
            suite.check_calibration({"eligible": True, "issues": [], "rows": data}, set(suite.SERVERS),
                                    lambda r: r["id"])

        check(rows)
        for data in (rows[:1], rows * 2, [rows[0], rows[0]]):
            with self.assertRaises(ValueError):
                check(data)
        for bad in ({"eligible": 1}, {"rps_delta_pct": -5.001}, {"p95_delta_pct": float("nan")}):
            with self.assertRaises(ValueError):
                check([rows[0], {**rows[1], **bad}])

    def test_calibration_requires_exact_scope_and_verdict_for_paired_failures(self):
        good = {"server": "honua", "eligible": True, "rps_delta_pct": 1, "p95_delta_pct": 5}
        bad = {"server": "geoserver", "eligible": False, "rps_delta_pct": 2, "p95_delta_pct": -6}
        report = {"eligible": False, "issues": ["geoserver p95 exceeds 5%"], "rows": [good, bad]}

        def failures(actual):
            return suite.classify_calibration(actual, set(suite.SERVERS), lambda row: row["server"])

        self.assertEqual(failures(report), [bad])
        for changes in ({"eligible": True}, {"issues": []}, {"rows": [bad]}, {"rows": [bad, bad]},
                        {"rows": [dict(good, p95_delta_pct=6), bad]}):
            with self.assertRaises(ValueError):
                failures({**report, **changes})

    def test_raster_rate_allows_only_adjacent_floats_for_fractional_counts(self):
        def count(value, passes=1, fails=568):
            metric = {"passes": passes, "fails": fails, "value": value}
            return raster.raster_errors({"errors": metric}, 569, "errors")

        # Observed k6 warmup rate for a single failed hd512 request.
        self.assertEqual(count(0.001757469244288225), 1)
        for direction in (0.0, 1.0):
            adjacent = math.nextafter(1 / 569, direction)
            self.assertEqual(count(adjacent), 1)
            with self.assertRaises(ValueError):
                count(math.nextafter(adjacent, direction))
        for value, passes, fails in ((math.nextafter(0, 1), 0, 569), (math.nextafter(1, 0), 569, 0),
                                     (1 / 569, 1, 567), (1 / 569, 2, 567), (None, 1, 568), (0, 1, 568)):
            with self.subTest(value=value, passes=passes), self.assertRaises(ValueError):
                count(value, passes, fails)

    def test_raster_counters_distinguish_tiff_body_failure_from_missing_evidence(self):
        def counter(passes, total):
            return {"passes": passes, "fails": total - passes, "value": passes / total}

        checks = {name: counter(4, 4) for name in (
            "status is 200", "content-type is tiff", "TIFF has requested dimensions")}
        checks[raster.TIFF_DIGEST_CHECK] = counter(3, 4)
        tag = "{bbox_size:small}"
        metrics = {"http_reqs": {"count": 4}, "iterations": {"count": 4}, "checks": counter(15, 16),
                   "errors": counter(1, 4), "http_req_failed": counter(0, 4),
                   "http_reqs" + tag: {"count": 3}, "errors" + tag: counter(1, 3),
                   "http_req_failed" + tag: counter(0, 3)}
        for metric in ("duration", "waiting", "receiving"):
            metrics["http_req_" + metric + tag] = {"p(95)": 1.2}
        raw = {"metrics": metrics, "root_group": {"checks": checks}}
        row = {"scenario": "small", "requests": 3, "errors": 1, "http_failures": 0,
               "delivered_body_bytes": 1000, "delivered_pixels": 128}
        dimensions = {"small": {"width": 8, "height": 8}}

        def review():
            return raster.raster_delivery(raw, [row], ["small"], dimensions, digest_checked=True)

        self.assertEqual(review(), ["1/4 TIFF digest checks failed including warmup",
                                    "small 1/3 response checks failed (0 HTTP failures)"])
        for key in ("requests", "errors", "delivered_pixels", "http_failures"):
            with self.subTest(key=key), patch.dict(row, {key: row[key] + 1}), self.assertRaises(ValueError):
                review()
        metrics["errors" + tag] = counter(0, 3)
        with self.assertRaises(ValueError):
            review()
        metrics["errors" + tag] = counter(1, 3)
        checks.pop(raster.TIFF_DIGEST_CHECK)
        with self.assertRaises(ValueError):
            review()

    def test_isolated_raster_warmup_withholds_only_the_incorrect_product(self):
        def rate(passes, total):
            return {"passes": passes, "fails": total - passes, "value": passes / total}

        selected = ["small", "medium"]
        settings = {"per_product_warmup": True, "window_mode": "aligned", "timeout_seconds": 10,
                    "scenario_duration_seconds": 30, "warmup_duration_seconds": 15,
                    "selected_scenarios": selected}
        tests = {"wcs": settings}
        self.save("benchmark-metadata.json", {"tests": tests})
        (self.root / "generators").mkdir()
        shapes = {}
        rows = []
        for server in suite.SERVERS:
            errors = int(server == "geoserver")
            checks = {name: rate(8, 8) for name in (
                "status is 200", "content-type is tiff", "TIFF has requested dimensions")}
            checks[raster.TIFF_DIGEST_CHECK] = rate(8 - errors, 8)
            checks[raster.HTTP_COMPLETE_CHECK] = rate(8, 8)
            metrics = {"http_reqs": {"count": 8, "rate": 8 / 120}, "iterations": {"count": 8},
                       "checks": rate(40 - errors, 40), "errors": rate(errors, 8), "http_req_failed": rate(0, 8)}
            shapes[server] = []
            for name in selected:
                shapes[server].append({"suite": "wcs", "request": name, "sha256": "f"*64,
                                       "dimensions": {"width": 8, "height": 8}})
                tag = "{bbox_size:" + name + "}"
                warm = "{warmup_product:" + name + "}"
                metrics.update({"http_reqs" + tag: {"count": 3}, "errors" + tag: rate(0, 3),
                                "http_req_failed" + tag: rate(0, 3), "http_reqs" + warm: {"count": 1},
                                "errors" + warm: rate(errors if name == "small" else 0, 1),
                                "http_req_failed" + warm: rate(0, 1),
                                "raster_output_pixels" + tag: {"count": 192},
                                "raster_response_body_bytes" + tag: {"count": 1200}})
                for metric in ("duration", "waiting", "receiving"):
                    metrics["http_req_" + metric + tag] = {"med": 2, "p(95)": 3, "p(99)": 4}
            file = self.save(f"{server}-wcs-run1.json", {"metrics": metrics, "root_group": {"checks": checks}})
            self.save("generators/" + file.name, {"summary_sha256": suite.sha256(file), "k6_status": 99 * errors,
                                                 "server": server, "suite": "wcs", "run": 1,
                                                 "raster_body_sha256": dict.fromkeys(selected, "f"*64)})
            rows.extend(raster.REPORT["raster_delivery_rows"](file, "wcs"))
        filename = "geoserver-wcs-run1.json"
        failures = {filename: suite.k6_results.file_failures(self.root / filename)}
        report = {"valid": False, "invalid_runs": failures, "raster_delivery": sorted(rows, key=lambda r: r["run"])}

        def isolate():
            return raster.isolate(self.root, tests, report, shapes)

        result, withheld, transport = isolate()
        self.assertEqual(transport, [])
        self.assertEqual(set(withheld), {"wcs/small"})
        self.assertIn("warmup", withheld["wcs/small"][0])
        self.assertEqual(set(result["results"]["geoserver"]["wcs"]), {"medium"})
        self.assertEqual(result["results"]["geoserver"]["wcs"]["medium"]["p95"], 3)
        self.assertFalse(report["valid"])
        with patch.dict(settings, {"timeout_seconds": 1}), self.assertRaisesRegex(ValueError, "elapsed"):
            isolate()
        raw = suite.load(self.root / filename)
        def replace_summary():
            file = self.save(filename, raw)
            receipt = suite.load(self.root / "generators" / filename)
            self.save("generators/" + filename, dict(receipt, summary_sha256=suite.sha256(file)))
            failures[filename] = suite.k6_results.file_failures(file)

        checks = raw["root_group"]["checks"]
        for name in ("status is 200", "content-type is tiff", "TIFF has requested dimensions"):
            checks[name] = rate(7, 8)
        raw["metrics"].update({"checks": rate(36, 40), "http_req_failed": rate(1, 8),
                               "http_req_failed{warmup_product:small}": rate(1, 1)})
        replace_summary()
        _, withheld, transport = isolate()
        self.assertEqual(transport, [])
        self.assertEqual(set(withheld), {"wcs/small"})
        self.assertIn("1 HTTP 500 XML", withheld["wcs/small"][0])
        # A classified explicit error does not stop k6, but this product stays withheld for both servers.
        original = dict(raw["metrics"])
        for metric in [name for name in original if name.startswith("errors")]:
            tag, total = metric.removeprefix("errors"), sum(original[metric][k] for k in ("passes", "fails"))
            raw["metrics"].update({"explicit_errors" + tag: original[metric], "wrong_answers" + tag: rate(0, total),
                                   "requests_started" + tag: {"count": total},
                                   "successful_duration" + tag: {"avg": 2, "med": 2, "p(95)": 3, "p(99)": 4, "max": 5}})
        replace_summary()
        suite.k6_results.record_exit_status(self.root / filename, 0)
        receipt = suite.load(self.root / "generators" / filename)
        self.save("generators/" + filename, dict(receipt, k6_status=0))
        with patch.dict(report, {"valid": True, "invalid_runs": {}}):
            self.assertEqual(set(isolate()[1]), {"wcs/small"})
        self.save("generators/" + filename, receipt)
        # A wrong answer makes k6 exit with code 99 and invalidates the file.
        for metric in [name for name in original if name.startswith("errors")]:
            tag = metric.removeprefix("errors")
            raw["metrics"].update({"wrong_answers" + tag: original[metric],
                                   "explicit_errors" + tag: raw["metrics"]["wrong_answers" + tag]})
        file = self.save(filename, raw)
        suite.k6_results.record_exit_status(file, 99)
        replace_summary()
        self.assertIn("k6 exited with status 99", failures[filename])
        self.assertEqual(set(isolate()[1]), {"wcs/small"})
        raw["metrics"] = original
        checks[raster.HTTP_COMPLETE_CHECK] = rate(7, 8)
        raw["metrics"]["checks"] = rate(35, 40)
        replace_summary()
        self.assertTrue(isolate()[2])
        raw["metrics"]["errors{warmup_product:medium}"] = rate(1, 1)
        file = self.save(filename, raw)
        with self.assertRaisesRegex(ValueError, "receipt"):
            isolate()
        receipt = suite.load(self.root / "generators" / filename)
        self.save("generators/" + filename, dict(receipt, summary_sha256=suite.sha256(file)))
        with self.assertRaisesRegex(ValueError, "warmup totals"):
            isolate()

    def test_wms_png_product_routes_dimensions_and_pixel_bounds_are_mandatory(self):
        renderer = runpy.run_path(str(suite.HERE / "replay-wms-raster.py"))

        def chunk(label, data):
            return len(data).to_bytes(4, "big") + label + data + zlib.crc32(label + data).to_bytes(4, "big")

        proofs = {}
        for product, (_, _, size) in renderer["WINDOWS"].items():
            arms = {}
            proofs[product] = {"arms": arms, "verdict": "Comparable", "reason": ""}
            header = size.to_bytes(4, "big") * 2 + bytes([8, 0, 0, 0, 0])
            rows = (b"\x00" + bytes(range(256)) * (size // 256)) * size
            body = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                    + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
            for server in suite.SERVERS:
                path = self.root / f"{product}-{server}.png"
                path.write_bytes(body)
                arms[server] = {"route": renderer["route"](server, product), "status": 200, "bytes": len(body),
                                "sha256": suite.sha256(path), "nonopaque_pixels": 0, "min_gray": 0, "max_gray": 255,
                                "mean_error": 0.25, "max_error": 1}
        # Structural fixture only. test_wms_raster_replay covers the real pixel decoder.
        renderer["audit_png"] = lambda *args: {"nonopaque_pixels": 0, "min_gray": 0, "max_gray": 255,
                                               "mean_error": 0.25, "max_error": 1}
        decoder = patch.object(suite.runpy, "run_path", return_value=renderer)
        decoder.start()
        self.addCleanup(decoder.stop)
        suite.check_wms_proofs(self.root, proofs)
        with self.assertRaisesRegex(ValueError, "pixel replay is required"):
            suite.check_wms_proofs(self.root, proofs, pixels=False)
        arm = proofs["native256"]["arms"]["honua"]
        for field, value in (("max_error", 3), ("mean_error", -1), ("mean_error", 0.2), ("nonopaque_pixels", 1),
                             ("max_gray", 0), ("route", "/wrong"), ("status", 500), ("bytes", 0)):
            with self.subTest(field=field), patch.dict(arm, {field: value}), self.assertRaises(ValueError):
                suite.check_wms_proofs(self.root, proofs)
        wrong_size = self.root / "native512-honua.png"
        shutil.copyfile(wrong_size, self.root / "native256-honua.png")
        arm.update(sha256=suite.sha256(wrong_size), bytes=wrong_size.stat().st_size)
        with self.assertRaisesRegex(ValueError, "dimensions"):
            suite.check_wms_proofs(self.root, proofs)

    def test_wms_moving_archive_required_only_for_moving_and_rejects_symlinks(self):
        archive = self.root / "moving-bodies.bin"
        with suite.wms_body_archive(self.root, False) as stream:
            self.assertIsNone(stream)
        with self.assertRaisesRegex(ValueError, "diagnostic only"):
            suite.wms_body_archive(self.root, True)
        archive.touch()
        with self.assertRaisesRegex(ValueError, "unexpected WMS moving archive"):
            suite.wms_body_archive(self.root, False)
        with suite.wms_body_archive(self.root, True) as stream:
            self.assertEqual(stream.read(), b"")
        target = archive.rename(self.root / "elsewhere.bin")
        archive.symlink_to(target)
        for moving in (False, True):
            with self.subTest(moving=moving), self.assertRaisesRegex(ValueError, "invalid WMS moving archive"):
                suite.wms_body_archive(self.root, moving)

    def test_wms_failed_responses_must_be_retained_with_matching_size_and_digest(self):
        bodies = self.root / "failed-bodies"
        bodies.mkdir()
        source = bodies / "error"
        source.write_bytes(b"<error/>")
        row = {"sha256": suite.sha256(source), "bytes": source.stat().st_size}
        path = source.rename(bodies / (row["sha256"] + ".body"))
        suite.check_failed_wms_body(self.root, row)
        with self.assertRaises(ValueError):
            suite.check_failed_wms_body(self.root, dict(row, sha256="../outside"))
        with self.assertRaises(ValueError):
            suite.check_failed_wms_body(self.root, dict(row, bytes=0))
        path.write_bytes(b"<other/>")
        with self.assertRaises(ValueError):
            suite.check_failed_wms_body(self.root, row)
        path.unlink()
        with self.assertRaises(ValueError):
            suite.check_failed_wms_body(self.root, row)
        for mode in ("fixed", "moving"):
            self.assertIn("--retain-failed-bodies", full_suite_plan.wms_job(mode)["argv"])

    def test_geotiff_calibration_withholds_both_arms_of_failed_product_only(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name("test_raster_calibration.py")))
        group = {"four": "four.json", "eight": "eight.json", "result": "report.json"}
        four, eight = (fixtures["raster"](cpus) for cpus in (4, 8))
        for summary in (four, eight):
            summary["manifest"].update(source_sha256=suite.PLAN["raster_source_sha256"], window_mode="aligned")
        pair = four["groups"][0]["pairs"][0]
        pair["failed_products"] = {"wcs/small": ["warmup digest mismatch"]}
        pair["scenarios"]["wcs/small"]["issues"] = ["invalid pair"]
        hashes = [suite.sha256(self.save(group[name], summary)) for name, summary in (("four", four), ("eight", eight))]
        self.save(group["result"], {**fixtures["compare"](four, eight), "inputs": hashes})
        withheld = {"raster/wcs/small/vu16": ["warmup digest mismatch"]}

        def verify(control_vu=None):
            def replay(path, cpus, levels, *, counts, hashes=None):
                if cpus == 8:
                    return eight, None, {}
                raw = {"metrics": {}, "root_group": {"checks": {suite.HTTP_COMPLETE_CHECK: {"fails": 0}}}}
                for tag, failed, http in (("warmup_product", 1, 0), ("bbox_size", 3, 2)):
                    key = "{" + tag + ":small}"
                    raw["metrics"]["errors" + key] = {"passes": failed}
                    raw["metrics"]["http_req_failed" + key] = {"passes": http}
                suite.count_tiff_failures(counts, raw, "geoserver", "wcs", {"small"})
                return four, None, withheld

            with patch.object(suite, "replay_raster", side_effect=replay), \
                    patch.object(suite, "raster_latencies", return_value=[20] * 5):
                return suite.raster_calibration(self.root, group, control_vu=control_vu)

        with self.assertRaisesRegex(ValueError, "calibration coverage mismatch"):
            verify(control_vu=4)
        _, products, failures = verify()
        self.assertEqual(products, {"wcs/small", "wcs/large"})
        self.assertEqual([(r["scenario"], r["server"]) for r in failures],
                         [("wcs/small", arm) for arm in suite.SERVERS])
        for row in failures:
            self.assertEqual(row["details"], ["GeoServer had 2 HTTP 500 XML responses on the 4-CPU generator",
                                              "GeoServer had 2 invalid HTTP 200 TIFF responses on the 4-CPU generator"])
        withheld["raster/wcs/large/vu16"] = ["missing digest"]
        with self.assertRaisesRegex(ValueError, "unverified TIFF"):
            verify()

    def test_calibration_reports_only_the_arms_with_verified_wms_failures(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name("test_raster_calibration.py")))
        group = {"four": "four.json", "eight": "eight.json", "result": "report.json"}
        four, eight = (fixtures["wms"](cpus) for cpus in (4, 8))
        first, second, *rest = suite.PLAN["wms_replay"]["products"]
        for summary, server, key in ((four, "honua", "warm_passed"), (eight, "geoserver", "passed")):
            summary["cells"] = [dict(summary["cells"][0], product=p) for p in (first, second, *rest)]
            cell = summary["cells"][0]
            cell.update(qualified=False, withheld_reasons=["private details"])
            for arm in cell["arms"].values():
                arm.update(attempted=100, passed=100, warm_attempted=5, warm_passed=5)
            cell["arms"][server][key] -= 1
        hashes = [suite.sha256(self.save(group[k], data)) for k, data in (("four", four), ("eight", eight))]
        self.save(group["result"], {**fixtures["compare"](four, eight), "inputs": hashes})
        with patch.object(suite, "replay_wms", side_effect=[four, eight]):
            _, _, failed = suite.raster_calibration(self.root, group, True)
        self.assertEqual([r["scenario"] for r in failed], [first, first])
        for row in failed:
            self.assertEqual(row["details"], ["Honua had 1 failed WMS image request on the 4-CPU generator",
                                              "GeoServer had 1 failed WMS image request on the 8-CPU generator"])

    def test_supplemental_calibration_matches_only_its_selected_load(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name("test_raster_calibration.py")))
        group = {"four": "four.json", "eight": "eight.json", "result": "report.json"}
        for name, wms, vu in (("wms", True, 1), ("raster", False, 4)):
            four, eight = (fixtures[name](cpus) for cpus in (4, 8))
            if wms:
                for summary in (four, eight):
                    summary["clients"] = [vu]
                    summary["cells"] = [dict(summary["cells"][0], product=p, clients=vu)
                                        for p in suite.PLAN["wms_replay"]["products"]]
                replay = [four, eight]
            else:
                for summary in (four, eight):
                    summary["groups"][0]["vus"] = vu
                    summary["manifest"].update(source_sha256=suite.PLAN["raster_source_sha256"], window_mode="aligned")
                replay = [(four, None, {}), (eight, None, {})]
            hashes = [suite.sha256(self.save(group[k], data)) for k, data in (("four", four), ("eight", eight))]
            self.save(group["result"], {**fixtures["compare"](four, eight), "inputs": hashes})
            with patch.object(suite, f"replay_{name}", side_effect=replay) as check_raw, \
                    patch.object(suite, "raster_latencies", return_value=[20] * 5):
                job, _, rejected = suite.raster_calibration(self.root, group, wms, control_vu=vu)
                self.assertFalse(rejected)
                self.assertEqual(job, "wms-fixed" if wms else "raster")
                calls = check_raw.call_args_list
                self.assertEqual([c.args[1] for c in calls], [4, 8])
                self.assertEqual([c.kwargs["control_vu"] if wms else c.args[2][0] for c in calls], [vu] * 2)
            with patch.object(suite, f"replay_{name}", side_effect=replay), self.assertRaisesRegex(
                    ValueError, "calibration coverage mismatch"):
                suite.raster_calibration(self.root, group, wms)

    def test_wms_calibration_needs_extended_trials_and_raw_receipts(self):
        fixtures = runpy.run_path(str(Path(__file__).with_name("test_raster_calibration.py")))
        group = {"four": "four/summary.json", "eight": "eight/summary.json", "result": "report.json"}
        inputs = {}
        spec = suite.PLAN["wms_replay"]
        for key, cpus in (("four", 4), ("eight", 8)):
            (self.root / key).mkdir()
            summary = fixtures["wms"](cpus)
            summary["source_sha256"] = suite.PLAN["raster_source_sha256"]
            summary["cells"] = [dict(summary["cells"][0], product=p) for p in spec["products"]]
            self.save(key + "/generator.json", summary["generator"])
            inputs[key] = summary

        def write_summary_and_report():
            hashes = [suite.sha256(self.save(group[k], data)) for k, data in inputs.items()]
            report = fixtures["compare"](*inputs.values())
            self.assertTrue(report["eligible"])
            self.save(group["result"], {**report, "inputs": hashes})

        write_summary_and_report()
        with self.assertRaisesRegex(ValueError, "attempts_per_block"):
            suite.raster_calibration(self.root, group, True)
        for summary in inputs.values():
            summary["attempts_per_block"] = spec["calibration_attempts"]
        write_summary_and_report()
        with self.assertRaisesRegex(ValueError, "clients"):
            suite.raster_calibration(self.root, group, True, control_vu=1)
        (self.root / "four/generator.json").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "generator.json"):
            suite.raster_calibration(self.root, group, True)

    def test_invalid_raster_requires_two_decoded_images_of_same_aligned_window(self):
        digest = suite.PLAN["raster_source_sha256"]
        pair = {"profile": suite.PLAN["raster"]["profile"], "pair": 1,
                "servers": suite.SERVERS, "vus": 1, "results_dir": "preflight"}
        manifest = self.save("raster.json", {
            "window_mode": "aligned", "source_sha256": digest, "scenarios": {"wcs": ["large"]}, "pairs": [pair],
        })
        (self.root / "preflight").mkdir()
        source = {"mask_sha256": "a" * 64, "sample_sha256": "b" * 64}
        dimensions = {"width": 256, "height": 256}

        def save(server, samples="b", bbox="same", status=200):
            window = {"status": "aligned", "output_size": 256, "bbox": bbox, "band": source}
            entry = {"suite": "wcs", "request": "large", "status": status, "image_format": "tiff",
                     "window_mode": "aligned", "raster_header_valid": True, "bytes": 2000,
                     "dimensions": dimensions, "expected_dimensions": dimensions,
                     "decoded_pixels": {"status": "decoded", "bands": [dict(source, sample_sha256=samples * 64)]}}
            self.save(f"preflight/{server}-response-shapes.json", {
                "server": server, "entries": [entry],
                "raster_source": {"status": "verified", "source_sha256": digest, "aligned_windows": {"large": window}},
            })

        save("honua")
        save("geoserver", "c")
        self.assertEqual(suite.invalid_raster(manifest)["failed"], {"wcs/large": ["geoserver"]})
        for args in (("b",), ("c", "other"), ("c", "same", 500), ("x",)):
            save("geoserver", *args)
            with self.assertRaises(ValueError):
                suite.invalid_raster(manifest)

    def pbf_gap(self):
        probes = {}
        query = ("f=pbf&where=1%3D1&outFields=*&returnGeometry=true&outSR=4326&resultRecordCount=100"
                 "&geometry=139.5650,35.5650,139.8150,35.8150&geometryType=esriGeometryEnvelope"
                 "&inSR=4326&spatialRel=esriSpatialRelIntersects")
        page = bytes.fromhex("12 14 0a 12 6a 04 0a 02 69 64 7a 0a 0a 02 30 01 12 04 1a 02 02 04")
        unsupported = b'{"error":{"code":400,"message":"Format pbf is not supported"}}'
        for server, body, media in (("honua", page, "application/x-protobuf"),
                                    ("geoserver", unsupported, "application/json")):
            path = self.root / f"{server}.bin"
            path.write_bytes(body)
            prefix = "/rest/services/default" if server == "honua" else "/geoserver/gsr/services/geobench"
            probes[server] = {"url": f"http://{server}{prefix}/FeatureServer/0/query?{query}", "status": 200,
                              "image_id": "sha256:" + str(len(probes))*64,
                              "content_type": media, "body": path.name, "sha256": suite.sha256(path)}
        return {"job": "benchmark-geoservices-pbf", "scenarios": ["small"],
                "reason": "Format pbf is not supported", "responses": probes}

    def test_pbf_gap_matches_both_measured_images(self):
        metadata = self.benchmark_metadata(gsr=True)
        self.save("benchmark-metadata.json", metadata)
        path = self.save("gap.json", self.pbf_gap())
        with self.assertRaisesRegex(ValueError, "no measured GeoServices"):
            suite.support_gap(path, self.jobs, benchmarks=[self.root])
        self.save("benchmark-metadata.json", {**metadata, "tests": {"geoservices-query": {}}})
        suite.support_gap(path, self.jobs, benchmarks=[self.root])
        for server in suite.SERVERS:
            receipt = self.pbf_gap()
            receipt["responses"][server]["image_id"] = "sha256:" + "f" * 64
            with self.subTest(server=server), self.assertRaisesRegex(ValueError, "differs from measured"):
                suite.support_gap(self.save(path, receipt), self.jobs, benchmarks=[self.root])

    def test_pbf_requires_decodable_point_and_id(self):
        self.pbf_gap()
        page = (self.root / "honua.bin").read_bytes()
        for invalid in (bytes.fromhex("12 10 0a 0e 6a 04 0a 02 69 64 7a 06 0a 01 61 12 01 62"),
                        page[:-1] + bytes([128]), page[:-2] + bytes([128, 1]),
                        page.replace(bytes([48, 1]), bytes([48, 0]))):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "invalid PBF"):
                full_suite_failures.check_pbf_page(invalid)

    def test_pbf_requires_int64_ids_and_bounded_coordinate_varints(self):
        def message(field, value):
            return bytes([field << 3 | 2, len(value)]) + value

        def page(identifier, x):
            attr = message(1, b"\x30" + identifier)
            point = message(2, message(3, x + b"\x04"))
            table = message(13, message(1, b"id")) + message(15, attr + point)
            return message(2, message(1, table))

        largest_id = b"\xff" * 8 + b"\x7f"
        max_packed = b"\xff" * 9 + b"\x01"
        overflow = b"\x80" * 9 + b"\x02"
        full_suite_failures.check_pbf_page(page(largest_id, max_packed))
        for invalid in (page(max_packed, b"\x02"), page(overflow, b"\x02"), page(b"\x01", overflow)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "invalid PBF"):
                full_suite_failures.check_pbf_page(invalid)

    def test_pbf_gap_requires_direct_response_evidence(self):
        receipt = self.pbf_gap()
        path = self.save("gap.json", receipt)
        self.assertEqual(suite.support_gap(path, self.jobs)["server"], "geoserver")
        (self.root / "geoserver.bin").write_text("new body")
        with self.assertRaisesRegex(ValueError, "modified"):
            suite.support_gap(path, self.jobs)
        for invalid in ({"status": 500}, {"status": 404}, {"url": "http://example.com/query"},
                        {"content_type": "application/octet-stream"}):
            receipt = self.pbf_gap()
            receipt["responses"]["geoserver"].update(invalid)
            with self.assertRaises(ValueError):
                suite.support_gap(self.save("gap.json", receipt), self.jobs)

    def test_readiness_only_excludes_the_exact_verified_support_scope(self):
        self.save("gap.json", self.pbf_gap())
        index = self.save("index.json", {"benchmark": [], "feature": [], "wms_replay": [], "raster": [],
                                         "benchmark_calibration": [], "raster_calibration": [], "wms_calibration": [],
                                         "unsupported": ["gap.json"]})
        unmatched = readiness.build(index)
        self.assertEqual(unmatched["counts"]["unsupported"], 0)
        self.assertTrue(any("no measured GeoServices" in issue for issue in unmatched["issues"]))
        metadata = self.benchmark_metadata(gsr=True)
        self.save("benchmark-metadata.json", {**metadata, "tests": {"geoservices-query": {}}})
        self.save(index, {**suite.load(index), "benchmark": ["."]})
        result = readiness.build(index)
        self.assertEqual(result["counts"], {"timed": 0, "unsupported": 1, "invalid": 0, "untimed": 0, "missing": 187})
        self.assertEqual(result["cells"]["benchmark-geoservices-pbf/small"],
                         {"status": "unsupported", "receipts": {"geoserver": "gap.json"}, "clients": 10})
        self.assertEqual(result["cells"]["benchmark-geoservices-pbf/medium"]["status"], "missing")
        (self.root / "geoserver.bin").write_text("changed")
        result = readiness.build(index)
        self.assertEqual(result["counts"]["missing"], 188)
        self.assertTrue(any("modified support probe" in issue for issue in result["issues"]))

    def test_pbf_requires_matching_inputs_and_an_actual_protobuf_page(self):
        receipt = self.pbf_gap()
        server = receipt["responses"]["honua"]
        server["url"] = server["url"].replace("resultRecordCount=100", "resultRecordCount=10")
        with self.assertRaisesRegex(ValueError, "window or page"):
            suite.support_gap(self.save("gap.json", receipt), self.jobs)
        receipt = self.pbf_gap()
        body = self.root / "honua.bin"
        body.write_bytes(b"plain text, no protobuf data")
        receipt["responses"]["honua"]["sha256"] = suite.sha256(body)
        with self.assertRaisesRegex(ValueError, "invalid PBF"):
            suite.support_gap(self.save("gap.json", receipt), self.jobs)

    def test_pbf_gap_requires_an_explicit_format_rejection_before_excluding_any_case(self):
        for body in ({"features": []}, {"features": [{"id": 1}]},
                     {"error": {"code": 400, "message": "Geometry type not supported", "source": "pbf"}},
                     {"error": {"code": 400, "message": "Unsupported geometry", "details": ["Format pbf"]}},
                     {"error": {"code": 400, "message": "Format pbf is not supported for this geometry"}},
                     {"error": {"code": 400, "message": "PBF not supported for envelopes",
                                "details": ["PBF not supported"]}},
                     {"error": {"code": 400, "message": "PBF not supported",
                                "details": ["Only unsupported for envelope geometry."]}},
                     {"error": {"code": 400, "message": "PBF not supported", "details": [None]}},
                     {"error": {"code": 400, "message": "Output format not supported"}},
                     {"error": {"code": 400, "details": "Format pbf is not supported"}}):
            with self.subTest(body=body):
                receipt = self.pbf_gap()
                receipt["scenarios"] = ["page1000"]
                server = receipt["responses"]["geoserver"]
                server["sha256"] = suite.sha256(self.save(server["body"], body))
                with self.assertRaisesRegex(ValueError, "unverified PBF"):
                    suite.support_gap(self.save("gap.json", receipt), self.jobs)

    def test_pbf_gap_rejects_duplicate_json_keys(self):
        for data in (b'{"error":{"code":400,"message":"Geometry error","message":"PBF not supported"}}',
                     b'{"error":null,"error":{"code":400,"message":"PBF not supported"}}'):
            with self.subTest(data=data):
                receipt = self.pbf_gap()
                server = receipt["responses"]["geoserver"]
                path = self.root / server["body"]
                path.write_bytes(data)
                server["sha256"] = suite.sha256(path)
                with self.assertRaisesRegex(ValueError, "duplicate PBF response key"):
                    suite.support_gap(self.save("gap.json", receipt), self.jobs)

    def test_pbf_json_error_requires_requested_format_and_explicit_rejection(self):
        receipt = self.pbf_gap()
        server = receipt["responses"]["geoserver"]
        path = self.save(server["body"], {"error": {"code": 400, "message": "Output format not supported",
                                                   "details": ["Format pbf is not supported"]}})
        server.update(content_type="", sha256=suite.sha256(path))
        self.assertEqual(suite.support_gap(self.save("gap.json", receipt), self.jobs)["server"], "geoserver")
        server["url"] = server["url"].replace("f=pbf", "f=json")
        with self.assertRaisesRegex(ValueError, "f=pbf"):
            suite.support_gap(self.save("gap.json", receipt), self.jobs)

    def test_shared_raster_requests_require_identical_urls_and_load(self):
        pairs, cells = [], set()
        expected = []
        for vu in (1, 4):
            expected.append([f"raster/{track}/small/vu{vu}" for track in ("cog-export", "wcs")])
            for rep in (1, 2):
                folder = f"trial-{vu}-{rep}"
                (self.root / folder).mkdir()
                pairs.append({"results_dir": folder, "vus": vu})
                entries = []
                for track, product in (("wcs", "small"), ("wcs", "medium"), ("cog-export", "small")):
                    cells.add(f"raster/{track}/{product}/vu{vu}")
                    entries.append({"suite": track, "request": product,
                                    "url": f"http://host/wcs?size={product}"})
                shapes = f"{folder}/geoserver-response-shapes.json"
                self.save(shapes, {"entries": entries})
        manifest = self.save("manifest.json", {"pairs": pairs})
        urls = suite.raster_request_urls(manifest, cells)
        self.assertEqual(suite.shared_raster_requests(urls), expected)
        for malformed in (entries[:-1], entries + entries[:1], entries[:-1] + [dict(entries[-1], url="wrong")],
                          entries[:-1] + [dict(entries[-1], url="http://host/wcs?size=medium")]):
            self.save(shapes, {"entries": malformed})
            with self.assertRaises(ValueError):
                suite.raster_request_urls(manifest, cells)

    def test_archive_index_requires_full_unique_coverage_and_all_calibrations(self):
        groups = {k: [name for name, job in self.jobs.items() if job["runner"] == k]
                  for k in ("feature", "benchmark", "wms_replay", "raster")}
        index = {**groups, "benchmark_calibration": [], "raster_calibration": {},
                 "wms_calibration": ["wms-moving", "wms-fixed"]}

        def verify(**overrides):
            return suite.verify(self.save("index.json", {**index, **overrides}))

        products = {s.rsplit("/", 1)[0] for s in self.jobs["raster"]["scenarios"]}
        levels = suite.PLAN["raster"]["vus"]

        def calibration(root, group, wms=False, *, control_vu=None, measurements):
            if control_vu is not None:
                rejected = []
                if not wms and control_vu == 4:
                    rejected.append({"scenario": "wcs/large", "server": "geoserver", "vus": 4, "eligible": False})
                return group["job"], suite.PLAN["wms_replay"]["products"] if wms else products, rejected
            return (group, suite.PLAN["wms_replay"]["products"], []) if wms else (
                "raster", set(group.get("products", products)), group.get("failed", []))

        with contextlib.ExitStack() as stack:
            feature_errors = {}

            def feature(path, jobs, *, invalid_measurements, replay_workers, benchmarks):
                if path.name == "feature-ogc-v2":
                    invalid_measurements.update(feature_errors)
                return path.name

            stack.enter_context(patch.object(suite, "feature", side_effect=feature))
            raster = stack.enter_context(patch.object(suite, "raster", return_value=("raster", {})))
            stack.enter_context(patch.object(suite, "wms_replay",
                                            side_effect=lambda p, jobs, *, measurements: (p.name, {})))
            map_failures = {}
            stack.enter_context(patch.object(suite, "benchmark_series", side_effect=lambda dirs, jobs:
                                             ({p.name for p in dirs}, map_failures, {})))
            support = stack.enter_context(patch.object(suite, "measured_support_gaps", return_value=[]))
            stack.enter_context(patch.object(suite, "raster_calibration", side_effect=calibration))
            standard = stack.enter_context(patch.object(suite, "benchmark_calibration"))
            stack.enter_context(patch.object(suite, "recorded_tile_tiers", return_value={"wmts": {"honua": "x"}}))
            self.assertTrue(verify()["complete"])
            self.assertEqual(verify()["tile_cache_tiers"], {"wmts": {"honua": "x"}})

            identify = {"job": "benchmark-geoservices-identify", "scenarios": ["small", "medium", "large"], "reason": "x"}
            support.return_value = [{**identify, "server": server, "receipt": server} for server in suite.SERVERS]
            both = verify()
            self.assertEqual((True, [], support.return_value), (both["accounted"], both["issues"], both["unsupported"]))
            self.assertEqual([f"benchmark-geoservices-identify/{size}" for size in ("large", "medium", "small")], both["unsupported_cells"])
            with patch.object(suite, "verify", return_value=both), patch.object(readiness.report, "measurements", return_value={}):
                cell = readiness.build("unused")["cells"]["benchmark-geoservices-identify/small"]
            self.assertEqual({"honua": "honua", "geoserver": "geoserver"}, cell["receipts"])
            support.return_value = []

            map_failures["benchmark-geoservices-export/small"] = ["pair 2: point map sample 1 differs"]
            clipped = verify()
            self.assertFalse(clipped["complete"])
            self.assertTrue(clipped["accounted"])
            self.assertEqual(clipped["invalid_cells"], list(map_failures))
            self.assertEqual(clipped["invalid_measurements"], map_failures)
            map_failures.clear()

            retry = ["first", "feature-ogc-v2"]
            other_features = [job for job in groups["feature"] if job != retry[1]]
            tuned = verify(v2_ogc_work_mem_mib=16)
            self.assertTrue(tuned["complete"])
            self.assertEqual(tuned["v2_ogc_work_mem_mib"], 16)
            self.assertNotIn("v2_ogc_work_mem_mib", verify())
            for value in (None, "16", 16.0, 32, True):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "work_mem"):
                    verify(v2_ogc_work_mem_mib=value)
            with self.assertRaisesRegex(ValueError, "legacy controls"):
                verify(v2_ogc_work_mem_mib=16, feature_control=retry)
            missing = verify(v2_ogc_work_mem_mib=16, feature=other_features)
            self.assertTrue(any("work_mem" in issue for issue in missing["issues"]))
            duplicate = verify(v2_ogc_work_mem_mib=16, feature=groups["feature"] + [retry[1]])
            self.assertFalse(duplicate["accounted"])
            controls = {"original": {"passed": False}, "repeat": {"passed": True}}
            with patch("feature_control_review.review", return_value=controls):
                self.assertTrue(verify(feature_control=retry)["complete"])
                self.assertFalse(verify(feature_control=retry, feature=other_features)["accounted"])
                self.assertFalse(verify(feature_control=retry[1:] * 2)["accounted"])
                controls["original"]["passed"] = True
                self.assertFalse(verify(feature_control=retry)["accounted"])
                controls["original"]["passed"] = False
                controls["repeat"]["passed"] = False
                self.assertFalse(verify(feature_control=retry)["accounted"])
                withheld = verify(feature_control=retry, feature=other_features)
                self.assertTrue(withheld["accounted"])
                self.assertFalse(withheld["complete"])
                self.assertEqual(len(withheld["invalid_cells"]), 15)
                self.assertEqual(withheld["feature_control"], controls)

            aliases = ["raster/cog-export/small/vu1", "raster/wcs/small/vu1"]

            def measured(path, jobs, *, requests, measurements):
                requests.update(dict.fromkeys(aliases, (1, "http://host/wcs?size=small")))
                return "raster", {}

            raster.side_effect = measured
            self.assertEqual(verify()["shared_raster_requests"], [aliases])
            raster.side_effect = None
            feature_errors["feature-ogc-v2/mixed:vus:100"] = ["pair1-geoserver measurement: 1 invalid response"]
            failed_windows = verify()
            self.assertFalse(failed_windows["complete"])
            self.assertTrue(failed_windows["accounted"])
            self.assertEqual(failed_windows["invalid_cells"], list(feature_errors))
            self.assertEqual(failed_windows["invalid_measurements"], feature_errors)
            feature_errors.clear()
            failures = {"raster/wcs/small/vu16": ["pair 1 geoserver wcs/small 1/3 response checks failed"]}
            raster.return_value = "raster", failures
            with_errors = verify()
            self.assertFalse(with_errors["complete"])
            self.assertTrue(with_errors["accounted"])
            self.assertEqual(with_errors["invalid_cells"], list(failures))
            self.assertEqual(with_errors["invalid_measurements"], failures)
            raster.return_value = "raster", {}
            self.assertFalse(verify(feature=groups["feature"] * 2)["complete"])
            self.assertFalse(verify(wms_calibration=["wms-moving"] * 2)["complete"])
            partial = verify(raster=[])
            self.assertEqual(len(partial["missing"]), 33)
            self.assertFalse(partial["complete"])
            self.save("gap.json", self.pbf_gap())
            unmatched = verify(benchmark=[], unsupported=["gap.json"])
            self.assertFalse(unmatched["complete"])
            self.assertFalse(unmatched["unsupported"])
            self.assertIn("benchmark-geoservices-pbf/small", unmatched["missing"])
            self.assertTrue(verify(unsupported=["gap.json"])["issues"])
            standard.return_value = [{"track": "spatial-bbox", "scenario": "small", "server": "honua"}]
            withheld = verify()
            self.assertEqual(len(withheld["invalid_cells"]), 9)
            self.assertIn("benchmark-pagination/deep", withheld["invalid_cells"])
            standard.return_value = []
            receipt = self.pbf_gap()
            receipt["scenarios"] = list(self.jobs[receipt["job"]]["scenarios"])
            self.save("all-pbf.json", receipt)
            measured = [name for name in groups["benchmark"] if name != receipt["job"]]
            metadata = self.benchmark_metadata(gsr=True)
            for name in measured:
                directory = self.root / name
                directory.mkdir(exist_ok=True)
                for server in suite.SERVERS:
                    shutil.copy(self.root / f"{server}-runtime.json", directory)
                for stage in ("before", "after"):
                    shutil.copy(self.root / f"geoserver-logging-{stage}.json", directory)
                self.save(directory / "benchmark-metadata.json",
                          {**metadata, "tests": {name.removeprefix("benchmark-"): {}}})
            withheld = verify(benchmark=measured, unsupported=["all-pbf.json"])
            self.assertTrue(withheld["accounted"])
            self.assertEqual(len(withheld["unsupported_cells"]), 4)
            self.assertFalse(withheld["complete"])
            self.assertEqual(standard.call_args.args[2], {"geoservices-pbf"})
            partial_gap = verify(benchmark=measured, unsupported=["gap.json"])
            self.assertFalse(partial_gap["accounted"])
            self.assertEqual(len(partial_gap["unsupported"]), 1)
            failed = {"scenario": "wcs/large", "server": "honua", "eligible": False}
            bad = verify(raster_calibration={"failed": [failed]})
            self.assertEqual(len(bad["invalid_cells"]), 3)
            self.assertTrue(bad["accounted"])
            self.assertFalse(bad["complete"])
            self.assertFalse(verify(raster=[], raster_calibration={"failed": [failed]})["accounted"])
            controls = [{"job": job, "vus": vu, "four": "4", "eight": "8", "result": "result"}
                        for job in ("raster", "wms-fixed", "wms-moving") for vu in (1, 4)]
            raster.return_value = "raster", {"raster/wcs/small/vu1": ["wrong TIFF"]}
            supplemental = verify(supplemental_calibration=controls, raster_calibration={"failed": [failed]})
            self.assertTrue(supplemental["accounted"])
            self.assertEqual(len(supplemental["invalid_cells"]), 4)
            self.assertIn("raster/wcs/large/vu1", supplemental["invalid_cells"])
            self.assertEqual(len(supplemental["supplemental_qualified_cells"]), 40)
            self.assertIn("raster/wcs/large/vu1", supplemental["supplemental_qualified_cells"])
            self.assertEqual(supplemental["supplemental_withheld_cells"],
                             ["raster/wcs/large/vu4", "raster/wcs/small/vu1"])
            self.assertEqual(len(supplemental["invalid_supplemental_calibrations"]), 1)
            for invalid_controls in (controls[:-1], controls * 2, [],
                                     [dict(controls[0], vus=True)] + controls[1:],
                                     [dict(controls[0], vus=16)] + controls[1:]):
                rejected = verify(supplemental_calibration=invalid_controls)
                self.assertFalse(rejected["accounted"])
                self.assertFalse(rejected["supplemental_qualified_cells"])
            raster.return_value = "raster", {}
            stack.enter_context(patch.object(suite, "invalid_raster",
                                             return_value={"job": "raster", "failed": {"wcs/large": ["geoserver"]}}))
            remaining = products - {"wcs/large"}
            raster.return_value = frozenset(f"raster/{s}/vu{v}" for s in remaining for v in levels), {}
            products_a = sorted(remaining)
            split = [{"products": products_a[:2]}, {"products": products_a[2:]}]
            invalid = verify(invalid_raster=["raster.json"], raster_calibration=split)
            self.assertFalse(invalid["complete"])
            self.assertTrue(invalid["accounted"])
            self.assertEqual(len(invalid["invalid_cells"]), 3)
            for partial in (split * 2, split[:1], [{}]):
                self.assertFalse(verify(invalid_raster=["raster.json"], raster_calibration=partial)["accounted"])
            standard.side_effect = ValueError("bad calibration")
            self.assertFalse(verify()["complete"])

    @staticmethod
    def gsr_oracle(config, values):
        def source(request):
            query = {k: v for k, v in request.items() if k not in ("expected_count", "expected_index")}
            return dict(query, expected=values[request["expected_index"]])

        return {key: [source(r) for r in config[key]] for key in ("requests", "preflight_requests")}

    def gsr_diagnostics(self):
        key = "v2"
        corpus = feature_contract.protocol_corpus(suite.load(full_suite_plan.ROOT / feature_contract.CORPORA[key]), "gsr")
        images = {"honua": {"id": "sha256:" + "b" * 64,
                            "labels": {"honua.runtime.compilation": "native-aot",
                                       "org.opencontainers.image.revision": "d" * 40}},
                  "geoserver": {"id": "sha256:" + "a" * 64}}
        self.save("campaign.json", {"images": images, "honua_compilation": "native-aot", "budget": feature_contract.BUDGET,
                                    "dataset_sha256": "a" * 64, "protocol": "gsr", "corpus_key": key, "servers": suite.SERVERS,
                                    "corpus": corpus, "compression": "identity", "number_matched_policy": "Exact"})
        attempts = []
        for server in suite.SERVERS:
            prefix = f"pair1-{server}"
            (self.root / prefix).mkdir(exist_ok=True)
            requests, rows = [], []
            specs = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
            for i, spec in enumerate(specs):
                fields = corpus["tables"][spec.get("table", corpus["table"])]["fields"]
                request = {**spec, "fields": fields, "expected_count": 1, "expected_index": i}
                request["url"] = feature_contract.request_url(server, "gsr", request, f"http://{server}:8080", corpus["limit"], corpus)
                requests.append(request)
                fail = server == "geoserver" and i == 1
                rows.append({"id": spec["id"], "expected": 1, "returned": 50 if fail else 1,
                             "failure": "wrong feature count" if fail else None})
            config = {"protocol": "gsr", "require_exact_count": False, "limit": corpus["limit"],
                      "compression": "identity", "requests": requests[:-1], "preflight_requests": requests[-1:],
                      "expected_file": "oracle-values.json"}
            counts = suite.PLAN["feature"]["v2_table_rows"]
            database = {"table_rows": counts, "rows": sum(counts.values()), "analyzed": True,
                        "settings": {"track_activity_query_size": "16384"}}
            values = [{"features": [{}]} for r in rows]
            self.save(f"{prefix}/database.json", database)
            self.save(f"{prefix}/oracle.json", self.gsr_oracle(config, values))
            self.save(f"{prefix}/oracle-values.json", values)
            self.save(f"{prefix}/preflight-input.json", config)
            self.save(f"{prefix}/preflight-preflight.json", rows)
            self.save(f"{prefix}/preflight.log", {"msg": "PREFLIGHT " + json.dumps(rows)})
            self.save(f"{prefix}/runtime.json", {server: {"container": str(len(attempts)) * 64, "cpus": 4,
                                                        "memory": 4 * 1024**3, "coreclr_mapped": False,
                                                        "image": images[server]["id"]}})
            if server == "geoserver":
                self.save(f"{prefix}/plugins.json", plugin_receipt("3.0.3-SNAPSHOT", gsr=True))
                for when in ("before", "after"):
                    self.save(f"{prefix}/geoserver-logging-{when}.json", geoserver_logging.expected_logging())
            hashes = {str(p.relative_to(self.root)): suite.sha256(p) for p in (self.root / prefix).iterdir()}
            attempts.append({"cleaned": True, "database_fingerprint": feature_contract.fingerprint(database),
                             "id": prefix, "server": server, "repetition": 1, "artifact_sha256": hashes,
                             "status": "passed" if server == "honua" else "failed"})
        self.save("attempts.json", attempts)
        return corpus, attempts, rows

    def test_invalid_feature_does_not_accept_ogc_preflight_diagnostics(self):
        for key in ("v1", "v2"):
            self.save("campaign.json", {"protocol": "ogc", "corpus_key": key})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "limited to GSR"):
                suite.invalid_feature(self.root, self.jobs)

    def test_preflight_log_requires_one_unambiguous_receipt_after_resealing(self):
        corpus, attempts, rows = self.gsr_diagnostics()
        attempt = attempts[1]
        name = f"{attempt['id']}/preflight.log"
        path = self.root / name
        original = path.read_text()

        def replay(text):
            path.write_text(text)
            attempt["artifact_sha256"][name] = suite.sha256(path)
            return full_suite_preflight.semantic_receipt(self.root, attempt, corpus, "gsr")

        summary = '\n    { expected_response:true }........: avg=1.7ms\n'
        self.assertEqual(replay(original + summary), replay(original))
        malformed = json.dumps(rows).replace('"id":', '"id":"wrong","id":', 1)
        for log in ("no receipt", original + "\n" + original,
                    original + '\n{"msg":"PREFLIGHT []"}',
                    original + '\n{"msg":"\\u0050REFLIGHT []"}',
                    '{"msg":"ignored",' + original[1:],
                    json.dumps({"msg": "PREFLIGHT " + malformed}),
                    json.dumps({"msg": "PREFLIGHT " + json.dumps([dict(rows[0], returned=True), *rows[1:]])})):
            with self.subTest(log=log[:80]), self.assertRaises(ValueError):
                replay(log)

    def test_gsr_rejects_redirected_service_or_order_probe_even_with_matching_oracle(self):
        _, attempts, _ = self.gsr_diagnostics()
        manifest = suite.load(self.root / "campaign.json")

        def redirect(attempt, old, new, *, probe_only=False):
            for filename in ("preflight-input.json", "oracle.json"):
                name = f"{attempt['id']}/{filename}"
                data = suite.load(self.root / name)
                requests = data["preflight_requests"] if probe_only else data["requests"] + data["preflight_requests"]
                for request in requests:
                    request["url"] = request["url"].replace(old, new)
                attempt["artifact_sha256"][name] = suite.sha256(self.save(name, data))

        redirect(attempts[1], "geoserver:8080", "other:8080")
        with self.assertRaisesRegex(ValueError, "incorrect geoserver GSR endpoint"):
            suite.gsr_inputs(self.root, manifest, attempts)
        manifest["isolated_generator"] = {"sut_host": "sut"}
        redirect(attempts[0], "honua:8080", "sut:5001")
        redirect(attempts[1], "other:8080", "sut:5002")
        suite.gsr_inputs(self.root, manifest, attempts)
        redirect(attempts[1], "sut:5002", "sut:5001", probe_only=True)
        with self.assertRaisesRegex(ValueError, "incorrect geoserver GSR endpoint"):
            suite.gsr_inputs(self.root, manifest, attempts)

    def test_failed_gsr_preflight_requires_sealed_inventory(self):
        _, attempts, _ = self.gsr_diagnostics()
        attempt = attempts[1]
        path = f"{attempt['id']}/plugins.json"
        del attempt["artifact_sha256"][path]
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "missing hash"):
            suite.invalid_feature(self.root, self.jobs)
        self.save(path, {"versions": plugin_receipt("3.0.3-SNAPSHOT", gsr=True)["versions"]})
        attempt["artifact_sha256"][path] = suite.sha256(self.root / path)
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "Missing GeoServer JAR inventory"):
            suite.invalid_feature(self.root, self.jobs)

    def test_failed_gsr_preflight_requires_sealed_production_logging(self):
        _, attempts, _ = self.gsr_diagnostics()
        attempt = attempts[1]
        hashes = attempt["artifact_sha256"]
        suite.invalid_feature(self.root, self.jobs)
        for when in ("before", "after"):
            name = f"{attempt['id']}/geoserver-logging-{when}.json"
            digest = hashes.pop(name)
            for state in ("unsealed", "modified", "wrong profile"):
                if state == "modified":
                    self.save(name, dict(geoserver_logging.expected_logging(), stdOutLogging=False))
                    hashes[name] = digest
                if state == "wrong profile":
                    hashes[name] = suite.sha256(self.root / name)
                self.save("attempts.json", attempts)
                with self.subTest(when=when, state=state), self.assertRaisesRegex(ValueError, "GeoServer logging"):
                    suite.invalid_feature(self.root, self.jobs)
            hashes[name] = suite.sha256(self.save(name, geoserver_logging.expected_logging()))
        self.save("attempts.json", attempts)
        suite.invalid_feature(self.root, self.jobs)

    def test_failed_gsr_preflight_belongs_to_measured_images_and_harness(self):
        self.gsr_diagnostics()
        manifest = suite.load(self.root / "campaign.json")
        manifest["harness"] = {"commit": "a" * 40}
        self.save("campaign.json", manifest)
        metadata = self.benchmark_metadata(gsr=True)
        self.save("benchmark-metadata.json", {**metadata, "tests": {"geoservices-query": {}}})
        for server in suite.SERVERS:
            with self.subTest(server=server), self.assertRaisesRegex(ValueError, f"{server} GSR campaign differs"):
                suite.invalid_feature(self.root, self.jobs, benchmarks=[self.root])
            path = self.root / f"{server}-runtime.json"
            runtime = suite.load(path)
            image = manifest["images"][server]["id"]
            runtime["services"][server].update(image_id=image, configured_image=image)
            self.save(path, runtime)
            metadata["server_images"][server] = image
            self.save("benchmark-metadata.json", {**metadata, "tests": {"geoservices-query": {}}})
        path = self.root / "geoserver-runtime.json"
        runtime = suite.load(path)
        service = runtime["services"]["geoserver"]
        jars = service["jar_sha256"]
        service["jar_sha256"] = jars[::-1]
        self.save(path, runtime)
        suite.invalid_feature(self.root, self.jobs, benchmarks=[self.root])
        service["jar_sha256"] = [*jars[:-1], "f" * 64 + jars[-1][64:]]
        self.save(path, runtime)
        with self.assertRaisesRegex(ValueError, "GSR JARs differ"):
            suite.invalid_feature(self.root, self.jobs, benchmarks=[self.root])
        service["jar_sha256"] = jars
        self.save(path, runtime)
        manifest["harness"]["commit"] = "b" * 40
        self.save("campaign.json", manifest)
        with self.assertRaisesRegex(ValueError, "different GeoServices harness"):
            suite.invalid_feature(self.root, self.jobs, benchmarks=[self.root])
        with self.assertRaisesRegex(ValueError, "no measured GeoServices"):
            suite.invalid_feature(self.root, self.jobs, benchmarks=[])

    def test_gsr_rejects_unverified_database_and_oracle_even_with_matching_counts(self):
        _, attempts, _ = self.gsr_diagnostics()
        for filename in ("database.json", "oracle.json"):
            name = "pair1-honua/" + filename
            path = self.root / name
            original = path.read_bytes()
            old_hash = attempts[0]["artifact_sha256"][name]
            path.unlink()
            with self.assertRaisesRegex(ValueError, "missing or modified"):
                suite.invalid_feature(self.root, self.jobs)
            tampered = json.loads(original)
            if filename == "database.json":
                tampered["content"] = "other data"
            else:
                tampered["preflight_requests"][0]["expected"]["features"][0]["id"] = 7
            self.save(name, tampered)
            with self.assertRaisesRegex(ValueError, "missing or modified"):
                suite.invalid_feature(self.root, self.jobs)
            attempts[0]["artifact_sha256"][name] = suite.sha256(path)
            self.save("attempts.json", attempts)
            with self.assertRaisesRegex(ValueError, "fixture or oracle"):
                suite.invalid_feature(self.root, self.jobs)
            path.write_bytes(original)
            attempts[0]["artifact_sha256"][name] = old_hash
            self.save("attempts.json", attempts)

    def test_gsr_rechecks_point_fixture_size_and_query_tracking_even_when_both_receipts_agree(self):
        _, attempts, _ = self.gsr_diagnostics()
        manifest = dict(suite.load(self.root / "campaign.json"), corpus_key="v1")

        def replay(rows, query_size):
            database = {"rows": rows, "analyzed": True, "settings": {"track_activity_query_size": query_size}}
            for attempt in attempts:
                prefix = attempt["id"]
                # Point requests carry their expected features inline.
                requests = suite.load(self.root / prefix / "oracle.json")
                for filename, obj in (("database.json", database), ("preflight-input.json", requests)):
                    name = f"{prefix}/{filename}"
                    self.save(name, obj)
                    attempt["artifact_sha256"][name] = suite.sha256(self.root / name)
                attempt["database_fingerprint"] = feature_contract.fingerprint(database)
            suite.gsr_inputs(self.root, manifest, attempts)

        replay(100000, "16384")
        with self.assertRaisesRegex(ValueError, "100K analyzed points"):
            replay(99999, "16384")
        with self.assertRaisesRegex(ValueError, "track_activity_query_size"):
            replay(100000, "1024")

    def test_gsr_rejects_different_databases_or_oracles_and_managed_runtime(self):
        _, attempts, _ = self.gsr_diagnostics()
        honua = attempts[0]
        honua["database_fingerprint"] = "0" * 64
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "fixture or oracle"):
            suite.invalid_feature(self.root, self.jobs)
        honua["database_fingerprint"] = attempts[1]["database_fingerprint"]
        path = "pair1-honua/oracle-values.json"
        honua["artifact_sha256"][path] = suite.sha256(self.save(path, [{"features": []}]))
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "fixture or oracle"):
            suite.invalid_feature(self.root, self.jobs)
        path = "pair1-honua/runtime.json"
        runtime = suite.load(self.root / path)
        runtime["honua"]["coreclr_mapped"] = True
        honua["artifact_sha256"][path] = suite.sha256(self.save(path, runtime))
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "native Honua"):
            suite.invalid_feature(self.root, self.jobs)

    def test_invalid_feature_discloses_separate_post_validation_failures(self):
        _, attempts, _ = self.gsr_diagnostics()
        for error, text in [
            ("SQL trace requires executed source feature projections", "feature projections"),
            ("SQL trace requires executed source feature projections and source counts", "source counts"),
            ("Missing executed Honua planner-profile evidence", "planner profile"),
            ("private raw error", "subsequent campaign check"),
        ]:
            attempts[0].update(status="failed", error=error)
            self.save("attempts.json", attempts)
            result = suite.invalid_feature(self.root, self.jobs)
            self.assertNotIn("honua", result["failures"])
            self.assertIn(text, result["additional_failures"][0]["detail"])
            self.assertNotIn("private", str(result))

    def test_invalid_ordering_blocks_whole_track(self):
        _, attempts, rows = self.gsr_diagnostics()
        rows[-1].update(failure="wrong order")
        for name, data in (("preflight.log", {"msg": "PREFLIGHT " + json.dumps(rows)}),
                           ("preflight-preflight.json", rows)):
            name = f"pair1-geoserver/{name}"
            attempts[1]["artifact_sha256"][name] = suite.sha256(self.save(name, data))
        self.save("attempts.json", attempts)
        result = suite.invalid_feature(self.root, self.jobs)
        self.assertTrue(result["mandatory_ordering_failure"])
        self.assertCountEqual(result["scenarios"], self.jobs[result["job"]]["scenarios"])

    def gsr_pages(self, *, honua=None, geoserver=None):
        """Seal one preflight pair. Two searches fit in a page and all others match more rows."""
        corpus, attempts, _ = self.gsr_diagnostics()
        small = {"empty": 0, "road-bbox-medium": 3}
        reason = {"honua": honua or {}, "geoserver": geoserver or {}}
        for attempt in attempts:
            prefix = attempt["id"]
            config = suite.load(self.root / prefix / "preflight-input.json")
            values, rows = [], []
            for request in config["requests"] + config["preflight_requests"]:
                limit = request.get("limit", corpus["limit"])
                matched = small.get(request["id"], 60335)
                size = request["expected_count"] = min(limit, matched)
                values.append({"features": [{"id": i} for i in range(1, size + 1)], "matched": matched})
                row = {"id": request["id"], "expected": size, "returned": size, "failure": None}
                if attempt["server"] == "geoserver" and matched > limit:
                    row.update(returned=matched, failure="wrong feature count")
                row.update(reason[attempt["server"]].get(request["id"], {}))
                rows.append(row)
            for name, data in (("preflight-input.json", config), ("oracle-values.json", values),
                               ("oracle.json", self.gsr_oracle(config, values)), ("preflight-preflight.json", rows),
                               ("preflight.log", {"msg": "PREFLIGHT " + json.dumps(rows)})):
                name = f"{prefix}/{name}"
                attempt["artifact_sha256"][name] = suite.sha256(self.save(name, data))
            attempt["status"] = "failed" if any(row["failure"] for row in rows) else "passed"
        self.save("attempts.json", attempts)
        return corpus, attempts

    REORDERED = {"failure": "wrong ID sequence", "returnedIds": [3, 1, 2], "failureIgnoringOrder": None}
    GSR_GAP = "GeoServer 3.0.3-SNAPSHOT gsr ignores resultRecordCount"

    def test_paired_ignored_pages_are_unsupported_without_affecting_other_requests(self):
        self.gsr_pages()
        result = suite.invalid_feature(self.root, self.jobs)
        self.assertEqual(result["scenarios"], [])
        self.assertFalse(result["mandatory_ordering_failure"])
        gap, = result["unsupported"]
        self.assertEqual(gap["reason"], self.GSR_GAP)
        self.assertCountEqual(result["untimed"]["scenarios"], ["empty", "road-bbox-medium"])
        self.assertIn("mixed:vus:10", gap["scenarios"])
        self.assertEqual(len(gap["scenarios"]), 13)

        self.gsr_pages(geoserver={"road-bbox-medium": self.REORDERED})
        result = suite.invalid_feature(self.root, self.jobs)
        reasons = {s: gap["reason"] for gap in result["unsupported"] for s in gap["scenarios"]}
        self.assertEqual(reasons["parcel-equality"], self.GSR_GAP)
        self.assertEqual(reasons["road-bbox-medium"], "GeoServer 3.0.3-SNAPSHOT gsr ignores orderByFields")
        self.assertEqual(reasons["mixed:vus:10"], self.GSR_GAP + "/orderByFields")
        self.assertEqual(result["untimed"]["scenarios"], ["empty"])

    def test_only_parameters_observed_to_be_ignored_are_named(self):
        def ignored(returned, matched=500, **request):
            row = {"failure": "wrong feature count", "returned": returned}
            return gsr_page_gap.ignored_parameters(request, row, {"matched": matched}, 100)

        self.assertEqual(ignored(500), ("resultRecordCount",))
        self.assertEqual(ignored(500, offset=1000), ("resultRecordCount", "resultOffset"))
        self.assertEqual(ignored(60, matched=60, offset=10), ("resultOffset",))
        for returned in (99, 101, 499, 501):
            self.assertEqual(ignored(returned), ())

    def test_any_failure_of_the_other_server_withholds_the_gap_claim(self):
        failure = {"failure": "HTTP 500", "returned": None}
        for request in ("parcel-page-1000", "empty", "ordering-desc"):
            with self.subTest(request=request):
                self.gsr_pages(honua={request: failure})
                result = suite.invalid_feature(self.root, self.jobs)
                self.assertCountEqual(result["scenarios"], self.jobs["feature-gsr-v2"]["scenarios"])
                self.assertFalse({"unsupported", "untimed"} & result.keys())
                for scenario in result["scenarios"]:
                    self.assertRegex(readiness.report.reason(f"feature-gsr-v2/{scenario}", {"invalid_feature": [result]}),
                                     "Honua .*HTTP 500")

    def test_failed_sql_trace_withholds_the_gap_claim_and_is_reported(self):
        _, attempts = self.gsr_pages()
        attempts[0].update(status="failed", error="SQL trace requires executed source feature projections")
        self.save("attempts.json", attempts)
        result = suite.invalid_feature(self.root, self.jobs)
        self.assertCountEqual(result["scenarios"], self.jobs["feature-gsr-v2"]["scenarios"])
        self.assertFalse({"unsupported", "untimed"} & result.keys())
        for scenario in ("parcel-equality", "empty", "mixed:vus:10"):
            self.assertIn("Honua passed the response checks. The SQL trace did not verify feature projections",
                          readiness.report.reason(f"feature-gsr-v2/{scenario}", {"invalid_feature": [result]}))

    def test_only_evidence_of_ignored_parameters_is_a_page_gap(self):
        reordered = self.REORDERED
        for request, row in (
            ("empty", {"failure": "wrong feature count", "returned": 1}),
            ("road-bbox-medium", {"failure": "wrong attribute: status"}),
            ("road-bbox-medium", {"failure": "wrong ID sequence"}),
            ("road-bbox-medium", {**reordered, "returnedIds": [4, 1, 2]}),
            ("road-bbox-medium", {**reordered, "returnedIds": [1, 2, 3]}),
            ("road-bbox-medium", {**reordered, "failureIgnoringOrder": "wrong geometry"}),
            ("reproject-3857", {"returned": 60336}),
            ("reproject-3857", {"returned": 101}),
            ("reproject-3857", {"returned": 99}),
            ("reproject-3857", {"returned": None, "failure": "HTTP 500"}),
            ("reproject-3857", {"returned": None, "failure": "malformed JSON"}),
        ):
            with self.subTest(request=request, row=row):
                self.gsr_pages(geoserver={request: row})
                result = suite.invalid_feature(self.root, self.jobs)
                unsupported = [s for gap in result["unsupported"] for s in gap["scenarios"]]
                self.assertIn(request, result["scenarios"])
                self.assertNotIn(request, unsupported + result["untimed"]["scenarios"])
                self.assertIn("parcel-equality", unsupported)

    def test_page_gap_is_counted_apart_from_invalid_and_untimed_rows(self):
        self.gsr_pages(geoserver={"road-bbox-medium": {"failure": "wrong geometry"}})
        index = self.save("index.json", {"benchmark": [], "feature": [], "wms_replay": [], "raster": [],
                                         "benchmark_calibration": [], "raster_calibration": [], "wms_calibration": [],
                                         "invalid_feature": ["."]})
        manifest = suite.load(self.root / "campaign.json")
        self.save("campaign.json", {**manifest, "harness": {"commit": "a" * 40}})
        with patch.object(full_suite_failures, "check_geoservices_deployment"):
            coverage = suite.verify(index)
            result = readiness.build(index)
        # The road search is part of the mix, so all four mixed rows are invalid.
        self.assertEqual(result["counts"], {"timed": 0, "unsupported": 9, "invalid": 5, "untimed": 1, "missing": 173})
        self.assertEqual(coverage["unsupported"][0]["receipt"], ".")
        self.assertNotIn("feature-gsr-v2/empty", coverage["unaccounted"])
        self.assertFalse(coverage["complete"])
        cell = result["cells"]["feature-gsr-v2/empty"]
        self.assertEqual((cell["status"], cell["reason"]),
                         ("untimed", "Both servers passed this request. The campaign stopped before timing"))
        self.assertEqual(readiness.report.reason("feature-gsr-v2/parcel-equality", coverage), self.GSR_GAP)

    def test_captured_pages_cover_only_the_captured_request(self):
        page = {"request": "parcel-equality", "expected": 100, "returned": 60335, "matched": 60335}
        passed = ["parcel-equality", "parcel-page-1000", "ordering-desc"]
        self.assertEqual(full_suite_failures.gsr_captured_gap([page, page], passed), {"parcel-equality": ("resultRecordCount",)})
        self.assertEqual(full_suite_failures.gsr_captured_gap([page, {**page, "returned": 101}], passed), {})
        self.assertEqual(full_suite_failures.gsr_captured_gap([page, page], ["empty"]), {})
        heap = {"request": "parcel-equality", "matched": 60335, "failure": "java.lang.OutOfMemoryError: Java heap space"}
        self.assertEqual(full_suite_failures.gsr_captured_gap([page, heap], passed), {})

    def test_tile_tiers_are_unknown_unless_every_run_recorded_them(self):
        planned = suite.PLAN["benchmark"]["native_tile_delivery"]["wmts"]
        for i, entries in enumerate(([planned, planned], [planned, None], [None, None])):
            directories = []
            for j, tiers in enumerate(entries):
                directory = self.root / f"tiles-{i}-{j}"
                directory.mkdir()
                self.save(f"{directory.name}/benchmark-metadata.json",
                          {"tests": {"wmts": {"server_cache_tiers": tiers} if tiers else {}, "concurrent": {}}})
                directories.append(directory)
            self.assertEqual(suite.recorded_tile_tiers(directories), {"wmts": planned} if i == 0 else {})

    def test_gsr_heap_error_requires_attributed_container_trace_and_timeout(self):
        corpus, attempts, _ = self.gsr_diagnostics()
        attempt = attempts[1]
        attempt.update(rows={}, cleaned=True, error="Missing semantic preflight receipt")
        image = "sha256:" + "a" * 64
        manifest = {"corpus": corpus, "images": {"geoserver": {"id": image}}}
        prefix = self.root / "pair1-geoserver"
        (prefix / "preflight-preflight.json").unlink()

        def replace(filename, data):
            path = prefix / filename
            path.write_text(data if isinstance(data, str) else json.dumps(data))
            attempt["artifact_sha256"][str(path.relative_to(self.root))] = suite.sha256(path)

        config = suite.load(prefix / "preflight-input.json")
        config["requests"][0]["expected_count"] = 100
        replace("preflight-input.json", {**config, "tables": corpus["tables"], "vus": 1})
        oracle = suite.load(prefix / "oracle-values.json")
        oracle[0] = {"features": [{}] * 100, "matched": 110}
        replace("oracle-values.json", oracle)
        replace("runtime.json", {"geoserver": {"image": image, "container": "1"*64,
                                               "cpus": 4, "memory": 4 * 1024**3}})
        timeout = {"msg": "Request Failed", "time": "2026-12-15T11:10:15Z",
                   "error": f'Get "{config["requests"][0]["url"]}": request timeout'}
        replace("preflight.log", timeout)
        heap = "java.lang.OutOfMemoryError: Java heap space"
        replace("geoserver-container.log", heap)
        with self.assertRaisesRegex(ValueError, "heap failure"):
            full_suite_failures.gsr_heap_failure(self.root, manifest, attempt, corpus)
        replace("geoserver-container.log", heap + "\n\tat org.geoserver.gsr.api.map.QueryController.query(...)")
        result = full_suite_failures.gsr_heap_failure(self.root, manifest, attempt, corpus)
        self.assertEqual(result["matched"], 110)
        replace("geoserver-logging-after.json", dict(geoserver_logging.expected_logging(), stdOutLogging=False))
        with self.assertRaisesRegex(ValueError, "GeoServer logging"):
            full_suite_failures.gsr_heap_failure(self.root, manifest, attempt, corpus)
        replace("geoserver-logging-after.json", geoserver_logging.expected_logging())
        replace("preflight.log", json.dumps(timeout) + '\n{"msg":"PREFLIGHT []"}')
        with self.assertRaisesRegex(ValueError, "unexpected semantic preflight"):
            full_suite_failures.gsr_heap_failure(self.root, manifest, attempt, corpus)
        replace("preflight.log", {**timeout, "error": "Connection refused"})
        with self.assertRaisesRegex(ValueError, "parcel timeout"):
            full_suite_failures.gsr_heap_failure(self.root, manifest, attempt, corpus)
        with self.assertRaisesRegex(ValueError, "independent"):
            suite.fatal_feature([self.root], self.jobs)

    def test_gsr_fatal_pair_requires_independent_runs_and_consistent_preflight(self):
        corpus, attempts, _ = self.gsr_diagnostics()
        honua, geoserver = attempts
        image = "sha256:" + "a" * 64
        manifest = {**suite.load(self.root / "campaign.json"), "mode": "diagnostic", "smoke": True,
                    "budget": feature_contract.BUDGET, "reuse_fixture": False, "honua_compilation": "native-aot",
                    "owner": "first", "dataset_sha256": "a" * 64, "repetitions": 1}

        def put(attempt, filename, body):
            name = f"{attempt['id']}/{filename}"
            path = self.root / name
            path.write_text(body if isinstance(body, str) else json.dumps(body))
            attempt["artifact_sha256"][name] = suite.sha256(path)

        for attempt in attempts:
            attempt.update(cleaned=True, status="failed", rows={})
            config = suite.load(self.root / attempt["id"] / "preflight-input.json")
            config["requests"][0]["expected_count"] = 100
            put(attempt, "preflight-input.json", {**config, "tables": corpus["tables"], "vus": 1})
            oracle = suite.load(self.root / attempt["id"] / "oracle-values.json")
            oracle[0] = {"features": [{}] * 100, "matched": 110}
            put(attempt, "oracle-values.json", oracle)
            put(attempt, "oracle.json", self.gsr_oracle(config, oracle))
        rows = suite.load(self.root / honua["id"] / "preflight-preflight.json")
        rows[0].update(returned=100, expected=100)
        put(honua, "preflight.log", {"msg": "PREFLIGHT " + json.dumps(rows)})
        put(honua, "preflight-preflight.json", rows)
        honua["status"] = "passed"
        geoserver["error"] = "Missing semantic preflight receipt"
        (self.root / geoserver["id"] / "preflight-preflight.json").unlink()
        put(geoserver, "geoserver-container.log", "java.lang.OutOfMemoryError: Java heap space\n"
            "\tat org.geoserver.gsr.api.map.QueryController.query(...)")

        def run(num):
            put(geoserver, "runtime.json", {"geoserver": {"image": image, "container": str(num) * 64,
                                                         "cpus": 4, "memory": 4 * 1024**3}})
            put(geoserver, "preflight.log", {"msg": "Request Failed", "time": f"2026-12-15T11:10:1{num}Z",
                "error": f'Get "{config["requests"][0]["url"]}": request timeout'})
            self.save("campaign.json", {**manifest, "owner": str(num)})
            self.save("attempts.json", attempts)

        run(1)
        first = self.root / "first"
        first.mkdir()
        for path in ("campaign.json", "attempts.json", *[attempt["id"] for attempt in attempts]):
            if (self.root / path).is_dir():
                shutil.copytree(self.root / path, first / path)
            else:
                shutil.copy(self.root / path, first / path)
        with self.assertRaisesRegex(ValueError, "distinct"):
            suite.fatal_feature([first, self.root], self.jobs)
        run(2)
        runtime = suite.load(self.root / "pair1-honua/runtime.json")
        original = manifest["images"]["honua"]["id"]
        for image_id in ("sha256:" + "9" * 64, original):
            runtime["honua"]["image"] = manifest["images"]["honua"]["id"] = image_id
            put(honua, "runtime.json", runtime)
            run(2)
            if image_id != original:
                with self.assertRaisesRegex(ValueError, "same fixture and image"):
                    suite.fatal_feature([first, self.root], self.jobs)
        plugins = plugin_receipt("3.0.3-SNAPSHOT", gsr=True)
        plugins["sha256"][-1] = "f" * 64 + plugins["sha256"][-1][64:]
        put(geoserver, "plugins.json", plugins)
        run(2)
        with self.assertRaisesRegex(ValueError, "same fixture and image"):
            suite.fatal_feature([first, self.root], self.jobs)
        put(geoserver, "plugins.json", plugin_receipt("3.0.3-SNAPSHOT", gsr=True))
        run(2)
        receipt = suite.fatal_feature([first, self.root], self.jobs)
        self.assertEqual(receipt["honua_failures"], [])
        self.assertEqual(len(receipt["scenarios"]), 15)
        self.assertEqual(len(receipt["honua_passed_requests"]), 12)
        self.save("campaign.json", {**manifest, "owner": "2", "capture_gsr_page": True})
        geoserver["error"] = "GSR page retained for offline validation before k6"
        body = self.root / geoserver["id"] / "gsr-page.body"

        def capture(count, minute):
            put(geoserver, "gsr-page.body", {"features": [{"attributes": {"id": j}, "geometry": {}}
                                                          for j in range(count)]})
            put(geoserver, "gsr-page.json", {"url": config["requests"][0]["url"], "bytes": body.stat().st_size,
                                              "time": f"2026-12-15T11:{minute}:00Z", "status": 200, "encoding": "identity"})
            self.save("attempts.json", attempts)

        capture(100, 45)
        with self.assertRaisesRegex(ValueError, "oversized"):
            suite.fatal_feature([first, self.root], self.jobs)
        capture(101, 45)
        result = suite.fatal_feature([first, self.root], self.jobs)
        self.assertEqual(result["failures"][1]["returned"], 101)
        self.assertNotIn("unsupported", result)
        capture(110, 45)
        captured = self.root / "captured"
        captured.mkdir()
        for path in ("campaign.json", "attempts.json"):
            shutil.copy(self.root / path, captured / path)
        for attempt in attempts:
            shutil.copytree(self.root / attempt["id"], captured / attempt["id"])
        run(3)
        self.save("campaign.json", {**manifest, "owner": "3", "capture_gsr_page": True})
        capture(110, 50)
        result = suite.fatal_feature([captured, self.root], self.jobs)
        self.assertEqual(result["scenarios"], [])
        gap, = result["unsupported"]
        self.assertCountEqual(gap["scenarios"], ["parcel-equality", *(f"mixed:vus:{v}" for v in feature_contract.CONCURRENCY)])
        self.assertEqual(gap["reason"], self.GSR_GAP)
        self.assertIn("inferred from that request", result["untimed"]["reason"])
        self.assertEqual(len(result["untimed"]["scenarios"]), 15 - len(gap["scenarios"]))
        self.assertIn("parcel-page-1000", result["untimed"]["scenarios"])
        honua.update(status="failed", error="Missing executed Honua planner-profile evidence")
        self.save("attempts.json", attempts)
        result = suite.fatal_feature([captured, self.root], self.jobs)
        self.assertEqual(len(result["scenarios"]), 15)
        self.assertFalse({"unsupported", "untimed"} & result.keys())
        self.assertIn("planner profile", readiness.report.reason("feature-gsr-v2/empty", {"fatal_feature": [result]}))
        honua["status"] = "passed"
        del honua["error"]
        capture(101, 50)
        put(geoserver, "geoserver-logging-before.json", dict(geoserver_logging.expected_logging(), stdOutLogging=False))
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "GeoServer logging"):
            suite.fatal_feature([first, self.root], self.jobs)
        put(geoserver, "geoserver-logging-before.json", geoserver_logging.expected_logging())
        self.save("attempts.json", attempts)
        original = body.read_bytes()
        body.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "modified"):
            suite.fatal_feature([first, self.root], self.jobs)
        body.write_bytes(original)
        next(row for row in rows if row["id"] == "buffer-distance").update(
            failure="missing feature collection", returned=None)
        put(honua, "preflight.log", {"msg": "PREFLIGHT " + json.dumps(rows)})
        put(honua, "preflight-preflight.json", rows)
        honua["status"] = "failed"
        self.save("attempts.json", attempts)
        with self.assertRaisesRegex(ValueError, "inconsistent Honua preflight checks"):
            suite.fatal_feature([first, self.root], self.jobs)

    def test_invalid_feature_replays_matched_preflight_and_uses_actual_oracle(self):
        _, _, rows = self.gsr_diagnostics()
        result = suite.invalid_feature(self.root, self.jobs)
        self.assertEqual(result["failures"], {"geoserver": [rows[1]]})
        self.assertFalse(result["mandatory_ordering_failure"])
        self.assertCountEqual(result["scenarios"], [rows[1]["id"], *(f"mixed:vus:{v}" for v in feature_contract.CONCURRENCY)])
        self.save("diagnostic-limits.json", {"geoserver_max_features": 1000})
        with self.assertRaisesRegex(ValueError, "cap"):
            suite.invalid_feature(self.root, self.jobs)
        self.save("diagnostic-limits.json", {"geoserver_max_features": 2000})
        self.assertEqual(suite.invalid_feature(self.root, self.jobs)["limits"]["geoserver_max_features"], 2000)
        self.save("pair1-honua/oracle-values.json", [])
        with self.assertRaisesRegex(ValueError, "modified"):
            suite.invalid_feature(self.root, self.jobs)

    def test_malformed_or_empty_index_fails_closed(self):
        path = self.save("index.json", {})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(suite.main(["--verify", str(path)]), 1)
        self.assertFalse(json.loads(output.getvalue())["complete"])

    def test_v2_geometry_oracle_shared_including_descending_probe(self):
        runner = runpy.run_path(str(suite.HERE / "run-feature-campaign.py"))
        requests = [{"expected": {"features": [i]}} for i in (1, 2, 3)]
        config = {"requests": requests[:2], "preflight_requests": requests[2:]}
        runner["share_expected_values"](self.root, config)
        expected = suite.load(self.root / config["expected_file"])
        for i, request in enumerate(config["requests"] + config["preflight_requests"], 1):
            self.assertNotIn("expected", request)
            self.assertEqual(expected[request["expected_index"]]["features"], [i])
            self.assertEqual(request["expected_count"], 1)
        corpus = suite.load(full_suite_plan.ROOT / feature_contract.CORPORA["v2"])
        scoped = runner["diagnostic_subset"](corpus, ["road-bbox-medium"])
        self.assertEqual([r["id"] for r in scoped["requests"]], ["road-bbox-medium"])
        self.assertEqual(scoped["table"], "bench_roads")
        self.assertFalse(scoped["mixed"])
        mixed = runner["diagnostic_subset"](corpus, ["mixed:vus:10"])
        self.assertEqual({r["id"] for r in mixed["requests"]}, set(corpus["mixed"]))
        self.assertEqual(len(corpus["requests"]), 11)


if __name__ == "__main__":
    unittest.main()
