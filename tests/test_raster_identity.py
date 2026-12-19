"""Calibration must describe the deployment and products actually measured."""

import copy
import gzip
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite as suite
import geoserver_logging
import raster_identity


fixture = runpy.run_path(str(Path(__file__).with_name("test_raster_calibration.py")))
WMS = suite.PLAN["wms_replay"]
TIFF = suite.PLAN["raster"]


def wms(cpus, vu=16):
    trial = fixture["wms"](cpus)
    trial["source_sha256"] = suite.PLAN["raster_source_sha256"]
    trial["shared_replay_sha256"] = "1" * 64
    trial["replay_sha256"] = "2" * 64
    trial["generator"]["worker_sha256"] = "3" * 64
    trial["generator"]["identity"]["python_sha256"] = "4" * 64
    trial["bases"] = {"honua": "http://sut:8080", "geoserver": "http://sut:8081"}
    trial["resources_before"] = {
        role: {**trial["resources_before"].get(role, {}),
               "image_id": "sha256:" + "a" * 64, "container_id": "control"}
        for role in ("honua", "geoserver", "honua-db", "geoserver-db")
    }
    trial["resources_after"] = copy.deepcopy(trial["resources_before"])
    trial["clients"] = [vu]
    trial["attempts_per_block"] = WMS["calibration_attempts"]
    trial["cells"] = [dict(trial["cells"][0], product=name, clients=vu) for name in WMS["products"]]
    return trial


def oracles():
    return {name: {"arms": {arm: {"route": "/" + name, "sha256": "5" * 64, "bytes": 100} for arm in suite.SERVERS}}
            for name in [*WMS["products"], "edge_control"]}


def geotiff(cpus, vu=16):
    trial = fixture["raster"](cpus)
    trial["manifest"].update(source_sha256=suite.PLAN["raster_source_sha256"], window_mode=TIFF["window_mode"],
                             scenario_seconds=TIFF["measurement"], warmup_seconds=TIFF["warmup"],
                             timeout_seconds=TIFF["timeout"], separate_drain=True)
    group = trial["groups"][0]
    group.update(profile=TIFF["profile"], vus=vu)
    for index, pair in enumerate(group["pairs"], 1):
        pair["results_dir"] = f"pair-{index}"
        pair["workload"] = {"wcs": {"vus": vu, "selected_scenarios": ["small", "large"], "timeout_seconds": 10}}
        for server in pair["provenance"].values():
            server["geobench_dirty"] = False
            server["services"].setdefault("server", {})["image_id"] = "sha256:" + "a" * 64
        for scenario in pair["scenarios"].values():
            scenario["product_sha256"] = "b" * 64
    return trial


class RasterIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.measured = raster_identity.Measurements()

    def save(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def controls(self, trials):
        group = {"four": "4/summary.json", "eight": "8/summary.json", "result": "result.json"}
        paths = [self.save(group[key], trial) for key, trial in zip(("four", "eight"), trials, strict=True)]
        report = fixture["compare"](*trials)
        self.assertTrue(report["eligible"], report)
        self.save(group["result"], {**report, "inputs": [suite.sha256(path) for path in paths]})
        return group

    def test_wms_controls_require_same_images_even_when_trials_agree(self):
        measurement = wms(8)
        measurement["attempts_per_block"] = WMS["attempts"]
        for snapshot in ("resources_before", "resources_after"):
            measurement[snapshot]["honua"]["container_id"] = "new-container"
        for path in ("measured", "4", "8"):
            self.save(f"{path}/oracles.json", oracles())
        with patch.object(suite, "replay_wms", return_value=measurement) as replay:
            suite.wms_replay(self.root / "measured", {"wms-fixed": {"id": "wms-fixed"}}, measurements=self.measured)
            self.assertIs(replay.call_args.kwargs["block_hashes"], self.measured.wms_blocks)
            self.assertIs(replay.call_args.kwargs["pixel_cache"], self.measured.wms_pixels)
        for vu in (16, 4):
            trials = [wms(cpus, vu) for cpus in (4, 8)]
            with patch.object(suite, "replay_wms", side_effect=trials) as replay:
                self.assertEqual(suite.raster_calibration(self.root, self.controls(trials), True,
                                                         control_vu=vu, measurements=self.measured),
                                 ("wms-fixed", set(WMS["products"]), []))
                self.assertEqual(replay.call_count, 2)
                for call in replay.call_args_list:
                    self.assertIs(call.kwargs["block_hashes"], self.measured.wms_blocks)
                    self.assertIs(call.kwargs["pixel_cache"], self.measured.wms_pixels)
            for trial in trials:
                for snapshot in ("resources_before", "resources_after"):
                    trial[snapshot]["honua"]["image_id"] = "sha256:" + "f" * 64
            with patch.object(suite, "replay_wms", side_effect=trials), self.assertRaisesRegex(
                    ValueError, "wms-fixed calibration differs from measured resources"):
                suite.raster_calibration(self.root, self.controls(trials), True, control_vu=vu,
                                         measurements=self.measured)

    def test_wms_binds_mode_generator_origins_and_edge_control(self):
        self.measured.wms(wms(8), oracles(), calibration=False)
        control = wms(4)
        control["moving"] = True
        with self.assertRaisesRegex(ValueError, "no measured raster identity for wms-moving"):
            self.measured.wms(control, oracles(), calibration=True)
        control["moving"] = False
        for target, key, value in [(control["generator"], "worker_sha256", "0" * 64),
                                   (control["generator"]["identity"], "python_sha256", "0" * 64),
                                   (control, "replay_sha256", "0" * 64),
                                   (control["bases"], "geoserver", "http://sut:8082"),
                                   (control["bases"], "honua", "http://other:8080")]:
            with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaises(ValueError):
                self.measured.wms(control, oracles(), calibration=True)
        changed = oracles()
        changed["edge_control"]["arms"]["geoserver"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "differs from measured oracles"):
            self.measured.wms(control, changed, calibration=True)

    def test_reordered_and_recompressed_attempts_cannot_count_as_independent_trials(self):
        product = WMS["products"][0]
        labels = (1, 1, product, "honua")
        replay = {"order": lambda *args, **kwargs: [labels], "block_metrics": lambda rows: {}}
        spec = {"repetitions": 1, "products": [product], "clients": [1], "attempts": 2, "warm_per_client": 0}
        block = dict(repeat=1, clients=1, product=product, arm="honua", offsets=[], warm_attempted=0)
        rows = [f"1,1,{product},honua,0,{n},measure,{start},{start + 12},12,8,100,200,,{'5' * 64}"
                for n, start in enumerate((20, 41), 1)]

        def check(ledger, level):
            path = self.root / "attempts.csv.gz"
            with gzip.open(path, "wt", compresslevel=level) as stream:
                stream.write("repeat,clients,product,arm,worker,request,phase,start_ns,end_ns,total_ns,"
                             "headers_ns,bytes,status,error,sha256\n")
                stream.write("\n".join(ledger) + "\n")
            suite.check_wms_attempts(path, [block], oracles(), False, replay, spec,
                                     block_hashes=self.measured.wms_blocks)

        check(rows, 1)
        with self.assertRaisesRegex(ValueError, "reused WMS request timings"):
            check(rows[::-1], 9)

    def products(self, directory, names=("small", "large")):
        for rep in range(1, suite.REPETITIONS + 1):
            for port, arm in enumerate(suite.SERVERS, 8080):
                pair = Path(directory) / f"pair-{rep}"
                self.save(pair / f"{arm}-wcs-run1.json", {"metrics": {
                    **{"http_reqs{bbox_size:" + name + "}": {"count": 300} for name in names},
                    **{"http_req_duration{bbox_size:" + name + "}": {"p(95)": 20} for name in names}}})
                base = f"http://sut:{port}"
                self.save(pair / "generators" / f"{arm}-wcs-run1.json", {"endpoint": base})
                self.save(pair / f"{arm}-response-shapes.json", {
                    "entries": [{"suite": "wcs", "request": name, "url": f"{base}/wcs?size={name}",
                                 "sha256": "c" * 64} for name in names]})

    def latency_control(self, four, eight):
        trials = [geotiff(cpus, 1) for cpus in (4, 8)]
        for cpus, trial, value in zip(("4", "8"), trials, (four, eight), strict=True):
            self.products(cpus)
            scenario = trial["groups"][0]["scenarios"]["wcs/small"]
            scenario["arms"]["honua"]["p95"]["median"] = round(value, 1)
            for i in range(1, suite.REPETITIONS + 1):
                path = self.root / cpus / f"pair-{i}" / "honua-wcs-run1.json"
                data = json.loads(path.read_text())
                data["metrics"]["http_req_duration{bbox_size:small}"]["p(95)"] = value
                path.write_text(json.dumps(data))
        with patch.object(suite, "replay_raster", side_effect=[(t, {}, {}) for t in trials]):
            _, _, failures = suite.raster_calibration(self.root, self.controls(trials), control_vu=1)
        return failures

    def test_tiff_exactly_five_percent_passes(self):
        self.assertEqual(self.latency_control(6.1, 6.405), [])

    def test_tiff_near_boundary_requires_unrounded_calibration(self):
        failures = self.latency_control(20, 21.04)
        self.assertEqual(len(failures), 1)
        self.assertAlmostEqual(failures[0]["p95_delta_pct"], 5.2)
        self.assertEqual(failures[0]["display_p95_delta_pct"], 5)

    def test_tiff_calibration_binds_lower_load_and_shares_raw_hashes(self):
        for path in ("measured", "4", "8"):
            self.products(path)
        cells = frozenset({"raster/wcs/small/vu16", "raster/wcs/large/vu16"})
        jobs = {"raster": {"scenarios": ["wcs/small/vu16", "wcs/large/vu16"]}}
        with patch.object(suite, "replay_raster", return_value=(geotiff(8), cells, {})) as replay:
            suite.raster(self.root / "measured/manifest.json", jobs, measurements=self.measured)
            self.assertIs(replay.call_args.kwargs["hashes"], self.measured.k6_hashes)
        trials = [geotiff(cpus, 1) for cpus in (4, 8)]
        with patch.object(suite, "replay_raster", side_effect=[(t, cells, {}) for t in trials]) as replay:
            self.assertEqual(suite.raster_calibration(self.root, self.controls(trials),
                                                     control_vu=1, measurements=self.measured),
                             ("raster", {"wcs/small", "wcs/large"}, []))
            self.assertEqual(replay.call_count, 2)
            for call in replay.call_args_list:
                self.assertIs(call.kwargs["hashes"], self.measured.k6_hashes)
        for trial in trials:
            for pair in trial["groups"][0]["pairs"]:
                pair["server_tuning"]["max_connections"] = 100
        with patch.object(suite, "replay_raster", side_effect=[(t, cells, {}) for t in trials]), self.assertRaisesRegex(
                ValueError, "calibration differs from measured server tuning"):
            suite.raster_calibration(self.root, self.controls(trials), control_vu=1, measurements=self.measured)

    def test_tiff_rejects_ambiguous_generator_endpoint(self):
        self.products("measured")
        directory = self.root / "measured"
        receipt = directory / "pair-1/generators/honua-wcs-run1.json"
        receipt.write_text('{"endpoint":"http://other","endpoint":"http://sut:8080"}')
        with self.assertRaisesRegex(ValueError, "duplicate generator receipt key"):
            self.measured.geotiff(geotiff(8), directory, calibration=False)

    def test_tiff_split_products_and_drift_across_trials(self):
        self.products("measured")
        self.measured.geotiff(geotiff(8), self.root / "measured", calibration=False)
        self.products("control", ["small"])
        control = geotiff(4)
        control["manifest"]["scenarios"]["wcs"] = ["small"]
        for pair in control["groups"][0]["pairs"]:
            del pair["scenarios"]["wcs/large"]
            pair["workload"]["wcs"]["selected_scenarios"] = ["small"]
        self.measured.geotiff(control, self.root / "control", calibration=True)
        pair = control["groups"][0]["pairs"][-1]
        pair["failed_products"] = {"wcs/small": ["failed TIFF"]}
        server = pair["provenance"]["honua"]
        for target, key, value in [(server, "geobench_dirty", True),
                                   (server["services"]["driver"], "topology_sha256", "other"),
                                   (pair["scenarios"]["wcs/small"], "product_sha256", "0" * 64),
                                   (pair["workload"]["wcs"], "timeout_seconds", 20)]:
            with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaises(ValueError):
                self.measured.geotiff(control, self.root / "control", calibration=True)
        changed = Path("control") / pair["results_dir"] / "generators/honua-wcs-run1.json"
        self.save(changed, {"endpoint": "http://sut:8082"})
        with self.assertRaisesRegex(ValueError, "measurement differs from measured requests"):
            self.measured.geotiff(control, self.root / "control", calibration=False)

    def test_k6_result_reuse_across_manifests_is_rejected_before_audit(self):
        manifest = geotiff(8)["manifest"]
        manifest["pairs"] = [{"pair": rep, "vus": 16, "servers": suite.order(rep), "results_dir": f"pair-{rep}"}
                             for rep in range(1, suite.REPETITIONS + 1)]
        path = self.save("manifest.json", manifest)
        self.save("pair-1/benchmark-metadata.json", {
            "servers": suite.order(1), "tests": {"wcs": {}},
            "server_tuning": {"geoserver": {"logging_profile": geoserver_logging.PROFILE}},
        })
        for stage in ("before", "after"):
            self.save(f"pair-1/geoserver-logging-{stage}.json", geoserver_logging.expected_logging())
        for server in suite.SERVERS:
            self.save(f"pair-1/{server}-runtime.json", {"geobench_dirty": False})
        self.save("pair-1/honua-response-shapes.json", {"entries": []})
        raw = self.save("pair-1/honua-wcs-run1.json", {})
        with self.assertRaisesRegex(ValueError, "reused k6 result"):
            suite.replay_raster(path, 8, [16], hashes={suite.sha256(raw)})
