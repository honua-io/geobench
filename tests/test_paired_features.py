import gzip
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plugin_fixture import plugin_receipt, seal_plugins

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import geoserver_plugins
import paired_features as paired
from feature_evidence import artifact_matches
from feature_runtime import local_observer_placement


def point(metric, value):
    return json.dumps(
        {
            "type": "Point",
            "metric": "feature_" + metric,
            "data": {"value": value, "tags": {"phase": "measurement", "request": "bbox", "valid": "true"}},
        }
    )


class PairedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.plan = {
            "binding": "abc",
            "protocol": "ogc",
            "host_identity": {"boot_id": "local"},
            "scenarios": ["mixed:vus:10"],
            "measurement": 1,
        }
        self.generator = {"boot_id": "remote"}
        self.observer = {
            "valid": True,
            "attempts": [],
            "binding": "abc",
            "within_five_percent": True,
            "scenarios": [],
        }

    def sample(self, attempt, group):
        relative = f"{attempt}/{group}.jsonl"
        data = (
            "\n".join(point(k, v) for k, v in (("started", 1), ("completed", 1), ("latency", 3), ("invalid", 0)))
            + "\n"
            + json.dumps({"source": relative})
        )
        (self.root / (relative + ".gz")).write_bytes(gzip.compress(data.encode()))
        return {
            "raw_points": relative,
            "sha256": hashlib.sha256(data.encode()).hexdigest(),
            "measurement_seconds": 1,
            "throughput": 1,
            "p95": 3,
        }

    def pin_fixture_release(self):
        jars = plugin_receipt("3.0.3")["sha256"]
        digest = hashlib.sha256(b"".join((line + "\n").encode() for line in sorted(jars))).hexdigest()
        self.enterContext(patch.object(geoserver_plugins, "GEOSERVER_303_JAR_MANIFEST_SHA256", digest))

    def ledger(self, order, prefix, *, release="3.0.2", gsr=False):
        attempts = []
        for index, servers in enumerate(order, 1):
            for server in servers:
                key = f"{prefix}-{index}-{server}"
                (self.root / key).mkdir()
                attempts.append({"id": key, "repetition": index, "server": server, "status": "passed"})
                if server == "geoserver":
                    seal_plugins(self.root, attempts[-1], plugin_receipt(release, gsr=gsr))
        return attempts

    def fixtures(self):
        self.observer["attempts"] = self.ledger(paired.ORDER[:3], "observer")
        scenario = self.plan["scenarios"][0]
        summary = {}
        paired.write(self.root / "generator-probe.json", self.generator)
        for server in paired.SERVERS:
            isolated = self.ledger([[server]] * 3, "isolated")
            receipt = {
                "server": server,
                "binding": "abc",
                "scenario": scenario,
                "isolated_generator_identity": self.generator,
                "local_generator_identity": self.plan["host_identity"],
            }
            samples = {}
            for group in paired.GROUPS:
                attempts = isolated if group == "isolated_generator" else self.observer["attempts"]
                receipt[group] = [self.sample(a["id"], group) for a in attempts if a["server"] == server]
                samples[group] = [
                    dict(r, raw_points="/remote/" + self.root.name + "/" + r["raw_points"]) for r in receipt[group]
                ]
            self.observer["scenarios"].append(
                {"server": server, "scenario": scenario, "within_five_percent": True, "samples": samples}
            )
            paired.write(
                self.root / f"isolated-{server}-report.json",
                {
                    "valid": True,
                    "server": server,
                    "binding": "abc",
                    "isolated_generator_identity": self.generator,
                    "attempts": isolated,
                    "scenarios": {scenario: samples.pop("isolated_generator")},
                },
            )
            path = self.root / f"calibration-{server}.json"
            paired.write(path, receipt)
            summary[server] = {"receipt_sha256": paired.digest(path), "generator": self.generator}
        paired.write(self.root / "observer-group-report.json", self.observer)
        paired.write(self.root / "both-calibrations.json", {"binding": "abc", "receipts": summary})

    def test_bind_both_servers_and_recompute_remote_compressed_points(self):
        self.fixtures()
        paired.verify_calibrations(self.root, self.plan)
        path = self.root / "isolated-1-geoserver/isolated_generator.jsonl.gz"
        data = path.read_bytes()
        for bad in (data[:10], gzip.compress(b"{}"), data[:-8] + bytes(8)):
            path.write_bytes(bad)
            with self.assertRaisesRegex(ValueError, "geoserver calibration failed"):
                paired.verify_calibrations(self.root, self.plan)
        path.write_bytes(data)
        path.with_suffix("").write_bytes(b"")
        self.assertFalse(artifact_matches(path.with_suffix(""), hashlib.sha256(gzip.decompress(data)).hexdigest()))

    def test_binding_rejects_altered_receipt_and_calibration_drift(self):
        self.fixtures()
        for filename in ("generator-probe.json", "calibration-geoserver.json", "both-calibrations.json"):
            path = self.root / filename
            original = paired.read(path)
            paired.write(path, dict(original, boot_id="changed", binding="changed"))
            with self.assertRaises(ValueError):
                paired.verify_calibrations(self.root, self.plan)
            paired.write(path, original)
        paired.verify_calibrations(self.root, self.plan)

    def test_reject_logging_drift_independently_of_signed_attempt_status(self):
        attempts = self.ledger(paired.ORDER, "comparison")
        report = {"valid": True, "attempts": attempts}
        arm = next(a for a in attempts if a["server"] == "geoserver")
        key = f"{arm['id']}/geoserver-logging-after.json"
        path = self.root / key
        paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        arm["artifact_sha256"][key] = "0" * 64
        with self.assertRaisesRegex(ValueError, "logging"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        paired.write(path, dict(paired.read(path), stdOutLogging=False))
        arm["artifact_sha256"][key] = paired.digest(path)
        with self.assertRaisesRegex(ValueError, "logging"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_reject_unpaired_order_duplicate_ids_and_mismatched_plugin(self):
        attempts = self.ledger(paired.ORDER, "comparison")
        report = {"valid": True, "attempts": attempts}
        paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        for invalid in (attempts[::-1], attempts[:-1], [dict(a, id="same") for a in attempts]):
            with self.assertRaises(ValueError):
                paired.verify_attempts(self.root, dict(report, attempts=invalid), paired.ORDER, "ogc")
        plugins = plugin_receipt()
        plugins["versions"]["gs-ogcapi-features"] = "3.0.1"
        seal_plugins(self.root, attempts[1], plugins)
        with self.assertRaisesRegex(ValueError, "JAR inventory mismatch"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_exact_release_allowlist_per_protocol(self):
        self.pin_fixture_release()
        for protocol in ("ogc", "wms", "gsr"):
            legacy = "3.0.3-SNAPSHOT" if protocol == "gsr" else "3.0.2"
            for release in ("3.0.2", "3.0.3-SNAPSHOT", "3.0.3", "3.0.4-SNAPSHOT", "3.0.3-RC1"):
                with self.subTest(protocol=protocol, release=release):
                    attempts = self.ledger(paired.ORDER, f"{protocol}-{release}", release=release, gsr=protocol == "gsr")
                    report = {"valid": True, "attempts": attempts}
                    if release in {legacy, "3.0.3"}:
                        paired.verify_attempts(self.root, report, paired.ORDER, protocol)
                    else:
                        with self.assertRaisesRegex(ValueError, "Unexpected GeoServer release|requires a stable GeoServer"):
                            paired.verify_attempts(self.root, report, paired.ORDER, protocol)

    def test_reject_release_drift_even_between_allowed_releases(self):
        self.pin_fixture_release()
        for protocol, legacy in (("gsr", "3.0.3-SNAPSHOT"), ("ogc", "3.0.2"), ("wms", "3.0.2")):
            with self.subTest(protocol=protocol):
                attempts = self.ledger(paired.ORDER, protocol, release="3.0.3", gsr=protocol == "gsr")
                seal_plugins(self.root, attempts[-1], plugin_receipt(legacy, gsr=protocol == "gsr"))
                with self.assertRaisesRegex(ValueError, "plugin drift"):
                    paired.verify_attempts(self.root, {"valid": True, "attempts": attempts}, paired.ORDER, protocol)

    def test_calibration_and_measurement_must_use_same_release(self):
        self.pin_fixture_release()
        self.fixtures()
        attempts = self.ledger(paired.ORDER, "comparison", release="3.0.3")
        report = {"valid": True, "attempts": attempts}
        with self.assertRaisesRegex(ValueError, "plugin drift"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        def upgrade(path):
            ledger = paired.read(path)
            for attempt in ledger["attempts"]:
                if attempt["server"] == "geoserver":
                    seal_plugins(self.root, attempt, plugin_receipt("3.0.3"))
            paired.write(path, ledger)

        upgrade(self.root / "observer-group-report.json")
        with self.assertRaisesRegex(ValueError, "plugin drift"):
            paired.verify_calibrations(self.root, self.plan)
        upgrade(self.root / "isolated-geoserver-report.json")
        paired.verify_calibrations(self.root, self.plan)
        paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_reject_missing_or_mixed_gsr_even_when_optional(self):
        attempts = self.ledger(paired.ORDER, "test")
        report = {"valid": True, "attempts": attempts}
        with self.assertRaisesRegex(ValueError, "Missing or incompatible GeoServer plugins"):
            paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        plugins = plugin_receipt(gsr=True)
        plugins["versions"]["gs-gsr"] = "3.0.3-SNAPSHOT"
        plugins["sha256"][2] = plugins["sha256"][2].replace("3.0.2", "3.0.3-SNAPSHOT")
        seal_plugins(self.root, attempts[1], plugins)
        with self.assertRaisesRegex(ValueError, "Unexpected GeoServer release"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_retained_gsr_smoke_uses_measurement_release_and_sealed_receipt(self):
        self.pin_fixture_release()
        attempts = self.ledger(paired.ORDER, "comparison", release="3.0.3", gsr=True)
        report = {"valid": True, "attempts": attempts}
        smoke = self.root / "gsr-smoke"
        path = smoke / "pair1-geoserver/plugins.json"
        path.parent.mkdir(parents=True)
        control = {"id": "pair1-geoserver", "server": "geoserver"}
        seal_plugins(smoke, control, plugin_receipt("3.0.3-SNAPSHOT", gsr=True))
        paired.write(smoke / "report.json", {"attempts": [control]})
        with self.assertRaisesRegex(ValueError, "plugin drift"):
            paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        seal_plugins(smoke, control, plugin_receipt("3.0.3"))
        paired.write(smoke / "report.json", {"attempts": [control]})
        paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        paired.write(path, {**plugin_receipt("3.0.3"), "java": "changed"})
        with self.assertRaisesRegex(ValueError, "plugin receipt changed"):
            paired.verify_attempts(self.root, report, paired.ORDER, "gsr")

    def test_raw_inventory_must_match_versions_and_binaries(self):
        attempts = self.ledger(paired.ORDER, "comparison", release="3.0.3-SNAPSHOT", gsr=True)
        report = {"valid": True, "attempts": attempts}
        plugins = plugin_receipt("3.0.3-SNAPSHOT", gsr=True)
        jars = plugins["sha256"]
        seal_plugins(self.root, attempts[-1], {**plugins, "sha256": jars[::-1]})
        paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        for changed in ([], jars[:2] + jars[3:], jars + [jars[0]],
                        [jars[0].replace("3.0.3-SNAPSHOT", "3.0.2"), *jars[1:]],
                        [*jars[:-2], jars[-2].replace("3.0.3-SNAPSHOT", "3.0.2"), jars[-1]],
                        [*jars[:-1], "b" * 64 + jars[-1][64:]]):
            with self.subTest(changed=changed):
                seal_plugins(self.root, attempts[-1], {**plugins, "sha256": changed})
                with self.assertRaises(ValueError):
                    paired.verify_attempts(self.root, report, paired.ORDER, "gsr")

    def test_plugin_receipt_requires_exact_hash_and_unambiguous_raw_inventory(self):
        attempt = self.ledger([["geoserver"]], "control")[0]
        relative = f"{attempt['id']}/plugins.json"
        digest = attempt.pop("artifact_sha256")[relative]
        for hashes in (None, {}, {"plugins.json": digest}, {relative: "0" * 64}):
            with self.subTest(hashes=hashes), self.assertRaisesRegex(ValueError, "plugin receipt changed"):
                paired.plugin_identity(self.root, dict(attempt, artifact_sha256=hashes), "wms")
        plugins = plugin_receipt()
        path = seal_plugins(self.root, attempt, {"versions": plugins["versions"]})
        with self.assertRaisesRegex(ValueError, "Missing GeoServer JAR inventory"):
            paired.plugin_identity(self.root, attempt, "wms")
        for prefix in ('{"sha256":[],', '{"java":NaN,'):
            path.write_text(prefix + json.dumps(plugins)[1:])
            attempt["artifact_sha256"][relative] = paired.digest(path)
            with self.assertRaisesRegex(ValueError, "duplicate|non-finite"):
                paired.plugin_identity(self.root, attempt, "wms")

    def test_inventory_requires_unique_canonical_paths_even_when_all_attempts_agree(self):
        jars = plugin_receipt()["sha256"]
        for invalid in (jars + ["a" * 64 + jars[-1][64:]],
                        [jars[0].replace("/usr/local/", "/tmp/"), *jars[1:]],
                        [jars[0].replace("/lib/", "/lib/../lib/"), *jars[1:]],
                        [jars[0].replace("  /", " */"), *jars[1:]]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "GeoServer JAR path"):
                geoserver_plugins.plugin_inventory(invalid, "ogc")

    def test_pinned_release_rejects_consistent_replacement_across_all_attempts(self):
        attempts = self.ledger(paired.ORDER, "release", release="3.0.3")
        report = {"valid": True, "attempts": attempts}
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        self.pin_fixture_release()
        paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        plugins = plugin_receipt("3.0.3")
        jars = plugins["sha256"]
        for altered in (jars[:-1], jars + [jars[-1].replace(".jar", "-extra.jar")],
                        [*jars[:2], "f" * 64 + jars[2][64:], *jars[3:]]):
            for attempt in attempts:
                if attempt["server"] == "geoserver":
                    seal_plugins(self.root, attempt, {**plugins, "sha256": altered})
            with self.assertRaisesRegex(ValueError, "manifest differs"):
                paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    @patch.dict(os.environ, GEOBENCH_LOCAL_OBSERVER="1", GEOBENCH_OBSERVER_UNIT="geobench-wms")
    @patch("pathlib.Path.read_text", return_value="0-3,8-11\n")
    def test_observer_placement_checks_service_and_process(self, read_text):
        with patch("os.sched_getaffinity", return_value={0, 1, 2, 3, 8, 9, 10, 11}):
            self.assertIn("geobench-wms", local_observer_placement()["observer"]["service_cpus"])
            read_text.return_value = "0-15"
            with self.assertRaises(ValueError):
                local_observer_placement()
        read_text.return_value = "0-3,8-11"
        with patch("os.sched_getaffinity", return_value={0}), self.assertRaises(ValueError):
            local_observer_placement()
