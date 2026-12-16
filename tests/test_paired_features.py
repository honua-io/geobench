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

    def ledger(self, order, prefix):
        attempts = []
        for index, servers in enumerate(order, 1):
            for server in servers:
                key = f"{prefix}-{index}-{server}"
                (self.root / key).mkdir()
                attempts.append({"id": key, "repetition": index, "server": server, "status": "passed"})
                if server == "geoserver":
                    paired.write(
                        self.root / key / "plugins.json",
                        {"versions": {"gs-main": "3.0.2", "gs-ogcapi-features": "3.0.2"}},
                    )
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
