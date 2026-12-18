import gzip
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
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

    def ledger(self, order, prefix, *, release="3.0.2", gsr=False):
        attempts = []
        for index, servers in enumerate(order, 1):
            for server in servers:
                key = f"{prefix}-{index}-{server}"
                (self.root / key).mkdir()
                attempts.append({"id": key, "repetition": index, "server": server, "status": "passed"})
                if server == "geoserver":
                    plugins = ["gs-main", "gs-ogcapi-features"] + (["gs-gsr"] if gsr else [])
                    paired.write(self.root / key / "plugins.json", {"versions": dict.fromkeys(plugins, release)})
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

    def test_reject_unpaired_order_duplicate_ids_and_mismatched_plugin(self):
        attempts = self.ledger(paired.ORDER, "comparison")
        report = {"valid": True, "attempts": attempts}
        paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        for invalid in (attempts[::-1], attempts[:-1], [dict(a, id="same") for a in attempts]):
            with self.assertRaises(ValueError):
                paired.verify_attempts(self.root, dict(report, attempts=invalid), paired.ORDER, "ogc")
        paired.write(
            self.root / attempts[1]["id"] / "plugins.json",
            {"versions": {"gs-main": "3.0.2", "gs-ogcapi-features": "3.0.1"}},
        )
        with self.assertRaisesRegex(ValueError, "Unexpected GeoServer release"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_exact_release_allowlist_per_protocol(self):
        for protocol in ("ogc", "wms", "gsr"):
            legacy = "3.0.3-SNAPSHOT" if protocol == "gsr" else "3.0.2"
            for release in ("3.0.2", "3.0.3-SNAPSHOT", "3.0.3", "3.0.4-SNAPSHOT", "3.0.3-RC1"):
                with self.subTest(protocol=protocol, release=release):
                    attempts = self.ledger(paired.ORDER, f"{protocol}-{release}", release=release, gsr=protocol == "gsr")
                    report = {"valid": True, "attempts": attempts}
                    if release in {legacy, "3.0.3"}:
                        paired.verify_attempts(self.root, report, paired.ORDER, protocol)
                    else:
                        with self.assertRaisesRegex(ValueError, "Unexpected GeoServer release"):
                            paired.verify_attempts(self.root, report, paired.ORDER, protocol)

    def test_reject_release_drift_even_between_allowed_releases(self):
        for protocol, legacy in (("gsr", "3.0.3-SNAPSHOT"), ("ogc", "3.0.2"), ("wms", "3.0.2")):
            with self.subTest(protocol=protocol):
                attempts = self.ledger(paired.ORDER, protocol, release="3.0.3", gsr=protocol == "gsr")
                path = self.root / attempts[-1]["id"] / "plugins.json"
                paired.write(path, {"versions": dict.fromkeys(paired.read(path)["versions"], legacy)})
                with self.assertRaisesRegex(ValueError, "plugin drift"):
                    paired.verify_attempts(self.root, {"valid": True, "attempts": attempts}, paired.ORDER, protocol)

    def test_calibration_and_measurement_must_use_same_release(self):
        self.fixtures()
        attempts = self.ledger(paired.ORDER, "comparison", release="3.0.3")
        report = {"valid": True, "attempts": attempts}
        with self.assertRaisesRegex(ValueError, "plugin drift"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")
        for path in self.root.glob("observer-*-geoserver/plugins.json"):
            paired.write(path, {"versions": dict.fromkeys(paired.read(path)["versions"], "3.0.3")})
        with self.assertRaisesRegex(ValueError, "plugin drift"):
            paired.verify_calibrations(self.root, self.plan)
        for path in self.root.glob("isolated-*-geoserver/plugins.json"):
            paired.write(path, {"versions": dict.fromkeys(paired.read(path)["versions"], "3.0.3")})
        paired.verify_calibrations(self.root, self.plan)
        paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_reject_missing_or_mixed_gsr_even_when_optional(self):
        attempts = self.ledger(paired.ORDER, "test", release="3.0.3")
        report = {"valid": True, "attempts": attempts}
        with self.assertRaisesRegex(ValueError, "GSR version mismatch"):
            paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        path = self.root / attempts[1]["id"] / "plugins.json"
        plugins = paired.read(path)
        plugins["versions"]["gs-gsr"] = "3.0.3-SNAPSHOT"
        paired.write(path, plugins)
        with self.assertRaisesRegex(ValueError, "Unexpected GeoServer release"):
            paired.verify_attempts(self.root, report, paired.ORDER, "ogc")

    def test_retained_gsr_smoke_uses_measurement_release_and_sealed_receipt(self):
        attempts = self.ledger(paired.ORDER, "comparison", release="3.0.3", gsr=True)
        report = {"valid": True, "attempts": attempts}
        smoke = self.root / "gsr-smoke"
        path = smoke / "pair1-geoserver/plugins.json"
        path.parent.mkdir(parents=True)
        versions = paired.read(self.root / attempts[1]["id"] / "plugins.json")["versions"]
        paired.write(path, {"versions": dict.fromkeys(versions, "3.0.3-SNAPSHOT")})
        control = {"id": "pair1-geoserver", "server": "geoserver"}
        paired.write(smoke / "report.json", {"attempts": [control]})
        with self.assertRaisesRegex(ValueError, "plugin drift"):
            paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        paired.write(path, {"versions": versions})
        control["artifact_sha256"] = {"pair1-geoserver/plugins.json": paired.digest(path)}
        paired.write(smoke / "report.json", {"attempts": [control]})
        paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        paired.write(path, {"versions": versions, "java": "changed"})
        with self.assertRaisesRegex(ValueError, "plugin receipt changed"):
            paired.verify_attempts(self.root, report, paired.ORDER, "gsr")

    def test_raw_inventory_must_match_versions_and_binaries(self):
        attempts = self.ledger(paired.ORDER, "comparison", release="3.0.3", gsr=True)
        report = {"valid": True, "attempts": attempts}
        paths = [self.root / a["id"] / "plugins.json" for a in attempts if a["server"] == "geoserver"]
        versions = paired.read(paths[0])["versions"]
        jars = ["a" * 64 + f"  /WEB-INF/lib/{name}-3.0.3.jar" for name in [*versions, "gs-ogcapi-core"]]
        for path in paths:
            paired.write(path, {"versions": versions, "sha256": jars})
        paired.verify_attempts(self.root, report, paired.ORDER, "gsr")
        for changed in ([], jars[:-2] + jars[-1:], jars + [jars[0]],
                        [jars[0].replace("3.0.3", "3.0.2"), *jars[1:]],
                        [*jars[:-1], jars[-1].replace("3.0.3", "3.0.3-SNAPSHOT")],
                        ["b" + jars[0][1:], *jars[1:]]):
            with self.subTest(changed=changed):
                paired.write(paths[-1], {"versions": versions, "sha256": changed})
                with self.assertRaises(ValueError):
                    paired.verify_attempts(self.root, report, paired.ORDER, "gsr")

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
