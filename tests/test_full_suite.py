"""Publication matrix and its evidence gates."""

import contextlib
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite as suite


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
            self.assertEqual(set(job["scenarios"].values()), set(suite.CONCURRENCY))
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

    def test_repetition_and_server_order(self):
        name = "benchmark-concurrent"
        runs = [(order, {name: [f"{i}a", f"{i}b"]}) for i, order in enumerate(self.jobs[name]["orders"])]
        with patch.object(suite, "benchmark", side_effect=runs):
            self.assertEqual(suite.benchmark_series(range(5), self.jobs), {name})
        for invalid in (runs[:4], [runs[1], runs[0], *runs[2:]], [*runs[:4], runs[0]]):
            with patch.object(suite, "benchmark", side_effect=invalid), self.assertRaises(ValueError):
                suite.benchmark_series(range(len(invalid)), self.jobs)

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

    def pbf_gap(self):
        probes = {}
        for server, body, media in (("honua", b"\x08\x01", "application/x-protobuf"),
                                    ("geoserver", b'{"features":[]}', "application/json")):
            path = self.root / f"{server}.bin"
            path.write_bytes(body)
            probes[server] = {"url": f"http://{server}/FeatureServer/0/query?f=pbf", "status": 200, "image_id": "sha256:" + "0"*64,
                              "content_type": media, "body": path.name, "sha256": suite.sha256(path)}
        return {"job": "benchmark-geoservices-pbf", "scenarios": ["small"],
                "reason": "Returned JSON for f=pbf", "responses": probes}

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

    def test_pbf_json_error_requires_requested_format_and_explicit_rejection(self):
        receipt = self.pbf_gap()
        server = receipt["responses"]["geoserver"]
        path = self.save(server["body"], {"error": {"code": 400, "message": "Output format not supported",
                                                   "details": ["Format pbf is not supported"]}})
        server.update(content_type="", sha256=suite.sha256(path))
        self.assertEqual(suite.support_gap(self.save("gap.json", receipt), self.jobs)["server"], "geoserver")
        server["url"] = "http://geoserver/FeatureServer/0/query?f=json"
        with self.assertRaisesRegex(ValueError, "f=pbf"):
            suite.support_gap(self.save("gap.json", receipt), self.jobs)

    def test_archive_index_requires_full_unique_coverage_and_all_calibrations(self):
        groups = {k: [name for name, job in self.jobs.items() if job["runner"] == k]
                  for k in ("feature", "benchmark", "wms_replay", "raster")}
        index = {**groups, "benchmark_calibration": [], "raster_calibration": {},
                 "wms_calibration": ["wms-moving", "wms-fixed"]}

        def verify(**overrides):
            return suite.verify(self.save("index.json", {**index, **overrides}))

        products = {s.rsplit("/", 1)[0] for s in self.jobs["raster"]["scenarios"]}
        levels = suite.PLAN["raster"]["vus"]

        def calibration(root, group, wms=False):
            return (group, suite.PLAN["wms_replay"]["products"], []) if wms else (
                "raster", set(group.get("products", products)), group.get("failed", []))

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(suite, "feature", side_effect=lambda p, jobs: p.name))
            raster = stack.enter_context(patch.object(suite, "raster", return_value="raster"))
            stack.enter_context(patch.object(suite, "wms_replay", side_effect=lambda p, jobs: (p.name, {})))
            stack.enter_context(patch.object(suite, "benchmark_series", side_effect=lambda dirs, jobs:
                                             {p.name for p in dirs}))
            stack.enter_context(patch.object(suite, "raster_calibration", side_effect=calibration))
            standard = stack.enter_context(patch.object(suite, "benchmark_calibration"))
            self.assertTrue(verify()["complete"])
            self.assertFalse(verify(feature=groups["feature"] * 2)["complete"])
            self.assertFalse(verify(wms_calibration=["wms-moving"] * 2)["complete"])
            partial = verify(raster=[])
            self.assertEqual(len(partial["missing"]), 33)
            self.assertFalse(partial["complete"])
            self.save("gap.json", self.pbf_gap())
            explained = verify(benchmark=[], unsupported=["gap.json"])
            self.assertFalse(explained["complete"])
            self.assertEqual(len(explained["unsupported"]), 1)
            self.assertIn("benchmark-geoservices-pbf/small", explained["missing"])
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
            withheld = verify(benchmark=measured, unsupported=["all-pbf.json"])
            self.assertTrue(withheld["accounted"])
            self.assertEqual(len(withheld["unsupported_cells"]), 4)
            self.assertFalse(withheld["complete"])
            self.assertEqual(standard.call_args.args[2], {"geoservices-pbf"})
            self.assertFalse(verify(benchmark=measured, unsupported=["gap.json"])["accounted"])
            failed = {"scenario": "wcs/large", "server": "honua", "eligible": False}
            bad = verify(raster_calibration={"failed": [failed]})
            self.assertEqual(len(bad["invalid_cells"]), 3)
            self.assertTrue(bad["accounted"])
            self.assertFalse(bad["complete"])
            self.assertFalse(verify(raster=[], raster_calibration={"failed": [failed]})["accounted"])
            stack.enter_context(patch.object(suite, "invalid_raster",
                                             return_value={"job": "raster", "failed": {"wcs/large": ["geoserver"]}}))
            remaining = products - {"wcs/large"}
            raster.return_value = frozenset(f"raster/{s}/vu{v}" for s in remaining for v in levels)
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

    def gsr_diagnostics(self):
        key = "v2"
        corpus = suite.load(suite.ROOT / suite.CORPORA[key])
        self.save("campaign.json", {"protocol": "gsr", "corpus_key": key, "servers": suite.SERVERS,
                                    "corpus": corpus, "compression": "identity", "number_matched_policy": "Exact"})
        attempts = []
        for server in suite.SERVERS:
            prefix = f"pair1-{server}"
            (self.root / prefix).mkdir()
            requests, rows = [], []
            specs = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
            for i, spec in enumerate(specs):
                fields = corpus["tables"][spec.get("table", corpus["table"])]["fields"]
                request = {**spec, "fields": fields, "expected_count": 1, "expected_index": i}
                request["url"] = suite.request_url(server, "gsr", request, f"http://{server}", corpus["limit"], corpus)
                requests.append(request)
                fail = server == "geoserver" and i == 1
                rows.append({"id": spec["id"], "expected": 1, "returned": 50 if fail else 1,
                             "failure": "wrong feature count" if fail else None})
            config = {"protocol": "gsr", "require_exact_count": False, "limit": corpus["limit"],
                      "compression": "identity", "requests": requests[:-1], "preflight_requests": requests[-1:],
                      "expected_file": "oracle-values.json"}
            self.save(f"{prefix}/oracle-values.json", [{"features": [{}]} for r in rows])
            self.save(f"{prefix}/preflight-input.json", config)
            self.save(f"{prefix}/preflight-preflight.json", rows)
            self.save(f"{prefix}/preflight.log", {"msg": "PREFLIGHT " + json.dumps(rows)})
            hashes = {str(p.relative_to(self.root)): suite.sha256(p) for p in (self.root / prefix).iterdir()}
            attempts.append({"id": prefix, "server": server, "repetition": 1, "artifact_sha256": hashes,
                             "status": "passed" if server == "honua" else "failed"})
        self.save("attempts.json", attempts)
        return corpus, attempts, rows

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
            suite.gsr_heap_failure(self.root, manifest, attempt, corpus)
        replace("geoserver-container.log", heap + "\n\tat org.geoserver.gsr.api.map.QueryController.query(...)")
        result = suite.gsr_heap_failure(self.root, manifest, attempt, corpus)
        self.assertEqual(result["matched"], 110)
        replace("preflight.log", {**timeout, "error": "Connection refused"})
        with self.assertRaisesRegex(ValueError, "parcel timeout"):
            suite.gsr_heap_failure(self.root, manifest, attempt, corpus)
        with self.assertRaisesRegex(ValueError, "independent"):
            suite.fatal_feature([self.root], self.jobs)

    def test_invalid_feature_replays_matched_preflight_and_uses_actual_oracle(self):
        _, _, rows = self.gsr_diagnostics()
        result = suite.invalid_feature(self.root, self.jobs)
        self.assertEqual(result["failures"], {"geoserver": [rows[1]]})
        self.assertFalse(result["mandatory_ordering_failure"])
        self.assertCountEqual(result["scenarios"], [rows[1]["id"], *(f"mixed:vus:{v}" for v in suite.CONCURRENCY)])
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
        corpus = suite.load(suite.ROOT / suite.CORPORA["v2"])
        scoped = runner["diagnostic_subset"](corpus, ["road-bbox-medium"])
        self.assertEqual([r["id"] for r in scoped["requests"]], ["road-bbox-medium"])
        self.assertEqual(scoped["table"], "bench_roads")
        self.assertFalse(scoped["mixed"])
        mixed = runner["diagnostic_subset"](corpus, ["mixed:vus:10"])
        self.assertEqual({r["id"] for r in mixed["requests"]}, set(corpus["mixed"]))
        self.assertEqual(len(corpus["requests"]), 11)


if __name__ == "__main__":
    unittest.main()
