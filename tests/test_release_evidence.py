"""One release must cover timings, control arms and negative results."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite
import geoserver_plugins
import release_evidence as evidence
from feature_contract import fingerprint


class TestRelease(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pins = {"geoserver_version": "3.0.3", "honua_revision": "c" * 40, "geobench_commit": "d" * 40,
                     "images": {role: f"sha256:{idx:064x}" for idx, role in enumerate(sorted(evidence.ROLES))}}
        self.index = {"benchmark": [], "feature": [], "benchmark_calibration": [], "raster_calibration": [],
                      "wms_calibration": [], "raster": [], "wms_replay": [], "release": self.pins}
        self.jars = sorted(f"{idx:064x}  /usr/local/tomcat/webapps/geoserver/WEB-INF/lib/gs-{name}-3.0.3.jar"
                           for idx, name in enumerate(("main", "vectortiles", "gsr", "ogcapi-features")))
        digest = hashlib.sha256(("\n".join(self.jars) + "\n").encode()).hexdigest()
        self.enterContext(patch.object(geoserver_plugins, "GEOSERVER_303_JAR_COUNT", len(self.jars)))
        self.enterContext(patch.object(geoserver_plugins, "GEOSERVER_303_JAR_MANIFEST_SHA256", digest))
        self.harness = {"geobench_commit": "d" * 40, "geobench_dirty": False}
        self.labels = {"org.opencontainers.image.revision": "c" * 40, "honua.runtime.compilation": "native-aot"}

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(data).encode()
        path.write_bytes(content)
        return hashlib.sha256(content).hexdigest()

    def service(self, role):
        service = {"image_id": self.pins["images"][role], "memory_bytes": 4 * 1024**3,
                   "cpus": 4, "cpuset": evidence.PLACEMENT[role]}
        if role == "honua":
            service.update(coreclr_mapped=False, oci_labels=self.labels)
        elif role == "geoserver":
            service.update(jar_sha256=self.jars)
        return service

    def paired(self, name):
        results = {}
        image = self.pins["images"]["k6"]
        self.write(f"{name}/benchmark-metadata.json", {"load_generator": {"image_id": image}, "tests": {"wcs": {}}})
        for server in evidence.SERVERS:
            self.generator(name, server, image)
            services = {key: self.service(role) for key, role in evidence._services(server)}
            receipt = {**self.harness, "services": services, "dataset_sha256": evidence.SMALL}
            self.write(f"{name}/{server}-runtime.json", receipt)
            results[server] = receipt
        return results

    def generator(self, name, server, image, port=None):
        port = port or {"honua": 8081, "geoserver": 8082}[server]
        self.write(f"{name}/generators/{server}-wcs-run1.json",
                   {"image_id": image, "sut_host": "sut", "endpoint": f"http://sut:{port}",
                    "server": server, "suite": "wcs", "run": 1})

    def test_rejects_wrong_remote_image_port_and_data(self):
        self.index["benchmark_calibration"] = [{"four": ["four"], "eight": ["eight"]}]
        self.paired("four")
        self.paired("eight")
        self.generator("four", "geoserver", "sha256:" + "f" * 64)
        with self.assertRaisesRegex(ValueError, "remote k6"):
            self.verify()
        self.generator("four", "geoserver", self.pins["images"]["k6"], 8081)
        with self.assertRaisesRegex(ValueError, "target"):
            self.verify()
        receipt = self.paired("four")["honua"]
        self.write("four/honua-runtime.json", {**receipt, "dataset_sha256": "2" * 64})
        with self.assertRaisesRegex(ValueError, "fixture"):
            self.verify()

    def test_rejects_wrong_generator_on_raster_pair(self):
        self.index["raster"] = ["case.json"]
        self.write("case.json", {"scenarios": {"wcs": ["large"]}, "pairs": [{"results_dir": "pair"}]})
        self.paired("pair")
        self.generator("pair", "honua", "sha256:" + "f" * 64)
        with self.assertRaisesRegex(ValueError, "remote k6"):
            self.verify()

    def verify(self):
        return evidence.verify(self.root, self.index, "source", lambda path: {"failed": {"wcs/large": ["geoserver"]}})

    def test_legacy_campaign_cannot_claim_a_release(self):
        del self.index["release"]
        self.write("index.json", self.index)
        result = full_suite.verify(self.root / "index.json", require_release=True)
        self.assertFalse(result["release_verified"])
        self.assertIn("release pins required", result["issues"])
        self.assertNotIn("release pins required", full_suite.verify(self.root / "index.json")["issues"])

    def test_unaccounted_rows_cannot_qualify(self):
        self.write("index.json", self.index)
        self.assertFalse(full_suite.verify(self.root / "index.json")["release_verified"])
        self.pins["geoserver_version"] = "3.0.3-SNAPSHOT"
        with self.assertRaisesRegex(ValueError, "pinned"):
            self.verify()

    def test_detects_mixed_control_arms(self):
        self.index["benchmark"] = ["measurement"]
        self.index["benchmark_calibration"] = [{"four": ["control4"], "eight": ["control8"]}]
        self.paired("measurement")
        self.paired("control4")
        self.paired("control8")
        self.assertEqual(self.verify(), self.pins)
        for key, bad in (("coreclr_mapped", True), ("image_id", "sha256:" + "b" * 64), ("cpus", 8),
                         ("cpuset", "4-7"), ("memory_bytes", 0), ("oci_labels", {**self.labels,
                          "org.opencontainers.image.revision": "b" * 40})):
            with self.subTest(key=key):
                receipt = self.paired("control8")["honua"]
                receipt["services"]["honua"][key] = bad
                self.write("control8/honua-runtime.json", receipt)
                with self.assertRaises(ValueError):
                    self.verify()
        receipt = self.paired("control8")["geoserver"]
        receipt["services"]["geoserver"]["jar_sha256"] = self.jars[:-1]
        self.write("control8/geoserver-runtime.json", receipt)
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_substitute_runtime_fields(self):
        for actual, substitute, value in (("image_id", "image", self.pins["images"]["honua"]),
                                          ("cpus", "cpu_nanos", 4 * 10**9),
                                          ("memory_bytes", "memory", 4 * 1024**3)):
            with self.subTest(actual=actual):
                service = self.service("honua")
                service.pop(actual)
                service[substitute] = value
                with self.assertRaises(ValueError):
                    evidence._runtime("honua", service, self.pins)

    def test_checks_unsupported_probe_against_live_deployment(self):
        self.index["unsupported"] = ["pbf/receipt.json"]
        self.paired("pbf")
        response = {s: {"image_id": self.pins["images"][s]} for s in evidence.SERVERS}
        self.write("pbf/receipt.json", {"responses": response})
        self.verify()
        response["geoserver"]["image_id"] = "sha256:" + "e" * 64
        self.write("pbf/receipt.json", {"responses": response})
        with self.assertRaisesRegex(ValueError, "support probe"):
            self.verify()

    def test_replays_excluded_pixel_mismatches(self):
        self.index["invalid_raster"] = ["case.json"]
        self.write("case.json", {"scenarios": {"wcs": ["large"]}, "pairs": [{"results_dir": "pair"}]})
        self.paired("pair")
        with patch("raster_preflight.verify", return_value={"wcs/large": ["geoserver"]}) as replay:
            self.verify()
            replay.assert_called_once_with(self.root / "pair", {"wcs/large"}, "source")
            for bad in ({}, {"wcs/large": ["honua"]}):
                replay.return_value = bad
                with self.assertRaisesRegex(ValueError, "GeoTIFF"):
                    self.verify()

    def test_imagery_rechecks_both_snapshots_in_supplemental_control(self):
        resources = {}
        for server in evidence.SERVERS:
            resources[server] = self.service(server)
            resources[server + "-db"] = self.service("postgis")
        for receipt in resources.values():
            receipt["cpu_nanos"] = receipt.pop("cpus") * 10**9
        self.index["supplemental_calibration"] = [{"job": "wms-moving", "four": "four", "eight": "eight"}]
        summary = {**self.harness, "resources_before": resources, "resources_after": resources}
        for path in ("four", "eight"):
            self.write(path, summary)
        self.verify()
        summary["resources_after"] = {**resources, "honua": {**resources["honua"], "coreclr_mapped": True}}
        self.write("eight", summary)
        with self.assertRaisesRegex(ValueError, "Native AOT"):
            self.verify()

    def test_feature_observer_attempt_is_not_exempt(self):
        self.index["feature"] = ["feature"]
        images = {role: {"id": image} for role, image in self.pins["images"].items()}
        images["honua"]["labels"] = self.labels
        manifest = {"images": images, "corpus_key": "v2", "dataset_sha256": evidence.COMPLEX,
                    "harness": {"commit": "d" * 40, "dirty": False},
                    "host_identity": {"docker_engine": "engine"}, "effective_compose": {},
                    "generator_budget": {"cpus": 8, "memory_bytes": 4 * 1024**3}}

        def attempt(server, prefix):
            name = prefix + "-" + server
            hashes = {}
            runtime = {"docker_engine": "engine"}
            for key, role in evidence._services(server):
                service = self.service(role)
                service["container"] = hashlib.sha256((name + key).encode()).hexdigest()
                service["image"] = service.pop("image_id")
                service["memory"] = service.pop("memory_bytes")
                if role == "k6":
                    service["cpus"] = 8
                runtime[key] = service
            manifest["effective_compose"][server] = {"services": runtime}
            database = {"analyzed": True}
            artifacts = {"runtime.json": runtime, "database.json": database}
            if server == "geoserver":
                artifacts["plugins.json"] = {"sha256": self.jars}
            for file, value in artifacts.items():
                hashes[f"{name}/{file}"] = self.write(f"feature/{name}/{file}", value)
            return {"id": name, "server": server, "artifact_sha256": hashes, "cleaned": True,
                    "database_fingerprint": fingerprint(database)}

        self.write("feature/attempts.json", [attempt(server, "pair1") for server in evidence.SERVERS])
        observer = attempt("honua", "observer-ab-pair1")
        self.write("feature/observer-ab-report.json", {"attempts": [observer]})
        self.write("feature/campaign.json", {**manifest, "dataset_sha256": evidence.SMALL})
        with self.assertRaisesRegex(ValueError, "feature fixture"):
            self.verify()
        self.write("feature/campaign.json", manifest)
        self.verify()
        self.write("feature/observer-ab-report.json", {"attempts": [observer, observer]})
        with self.assertRaisesRegex(ValueError, "reused"):
            self.verify()
        self.write("feature/observer-ab-report.json", {"attempts": [observer]})
        self.write("feature/observer-ab-pair1-honua/runtime.json", {})
        with self.assertRaisesRegex(ValueError, "changed"):
            self.verify()
