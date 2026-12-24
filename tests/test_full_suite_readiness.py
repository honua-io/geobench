"""Only valid, complete primary pairs can count as timed in an incomplete archive."""

import contextlib
import gzip
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite_readiness as readiness

suite = readiness.suite


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.index = Path(temp.name) / "index.json"
        self.jobs = {job["id"]: job for job in suite.inventory()["jobs"]}
        self.index.write_text(json.dumps({"benchmark": [], "feature": ["."], "raster": [], "wms_replay": [],
                                          "benchmark_calibration": [], "raster_calibration": [{}],
                                          "wms_calibration": ["wms-moving", "wms-fixed"]}))
        self.index.with_name("campaign.json").write_text(json.dumps({"protocol": "ogc", "corpus_key": "v2"}))
        rows = {name: {"throughput": 50, "latency_ms": {"p95": 5}}
                for name in self.jobs["feature-ogc-v2"]["scenarios"]}
        self.attempts = [{"repetition": rep, "server": server, "rows": rows}
                         for rep in range(1, suite.REPETITIONS + 1) for server in suite.SERVERS]

    def check_archive(self, *, failed=None, missing_control=False):
        self.index.with_name("report.json").write_text(json.dumps({"attempts": self.attempts}))

        def feature(path, jobs, *, invalid_measurements, replay_workers, benchmarks):
            invalid_measurements.update(failed or {})
            return "feature-ogc-v2"

        def calibration(root, group, wms, *, measurements):
            name = group if wms else "raster"
            return name, {s.rsplit("/", 1)[0] for s in self.jobs[name]["scenarios"]}, []

        with patch.object(suite, "feature", side_effect=feature), \
                patch.object(suite, "raster_calibration", side_effect=calibration), \
                patch.object(suite, "benchmark_calibration", return_value=[]) as standard:
            if missing_control:
                standard.side_effect = ValueError("missing generator calibration")
            return readiness.build(self.index)

    def test_incomplete_archive_lists_all_clients_and_keeps_rejected_windows_out(self):
        name = "feature-ogc-v2/mixed:vus:100"
        result = self.check_archive(failed={name: ["one failed request"]})
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["counts"], {"timed": 14, "invalid": 1, "unsupported": 0, "untimed": 0, "missing": 173})
        self.assertEqual(result["cells"][name], {"clients": 100, "status": "invalid", "reason": "one failed request"})
        self.assertEqual(result["cells"]["feature-ogc-v2/mixed:vus:50"], {"clients": 50, "status": "timed"})
        self.assertEqual(result["cells"]["raster/wcs/small/vu4"], {"clients": 4, "status": "missing"})

    def test_missing_and_duplicate_pairs_block_candidate_timings(self):
        attempts = self.attempts
        for case, data in (("absent", attempts[:-1]), ("duplicate", attempts + attempts[-1:])):
            with self.subTest(case=case):
                self.attempts = data
                result = self.check_archive()
                self.assertIn("invalid paired measurements", result["issues"][0])
                self.assertEqual(result["counts"]["timed"], 0)
                self.assertEqual(result["counts"]["invalid"], 15)

    def test_verifier_issues_veto_coverage_without_collecting_metrics(self):
        with patch.object(readiness.report, "measurements") as metrics:
            result = self.check_archive(missing_control=True)
        metrics.assert_not_called()
        self.assertIn("missing generator calibration", result["issues"][0])
        self.assertEqual(result["counts"]["timed"], 0)
        self.assertEqual(result["counts"]["invalid"], 15)

    def test_duplicate_index_keys_cannot_hide_an_unsupported_receipt(self):
        original = self.index.read_text()
        self.index.write_text(original[:-1] + ',"unsupported":["unread.json"],"unsupported":[]}')
        with self.assertRaisesRegex(ValueError, "duplicate index key.*unsupported"):
            suite.verify(self.index)
        result = self.check_archive()
        self.assertEqual(result["counts"]["missing"], 188)
        self.assertIn("duplicate index key", result["issues"][0])

    def test_corrupt_wms_deflate_stream_preserves_matrix_and_blocks_timings(self):
        index = suite.load(self.index)
        index["wms_replay"] = ["."]
        self.index.write_text(json.dumps(index))
        # Valid gzip header followed by the reserved DEFLATE block type.
        self.index.with_name("attempts.csv.gz").write_bytes(bytes.fromhex("1f8b080000000000000307"))

        def read_attempts(directory, cpus, *, block_hashes, pixel_cache):
            with gzip.open(directory / "attempts.csv.gz", "rt") as stream:
                stream.read()

        with patch.object(suite, "replay_wms", side_effect=read_attempts):
            result = self.check_archive()
        self.assertEqual(len(result["issues"]), 1)
        self.assertTrue(result["issues"][0].startswith("wms_replay .: "))
        self.assertEqual(len(result["cells"]), 188)
        self.assertEqual(result["counts"], {"timed": 0, "invalid": 15, "unsupported": 0, "untimed": 0, "missing": 173})

    def test_only_a_complete_primary_matrix_can_return_success(self):
        rows = {f"{job['id']}/{scenario}": {"pairs": job.get("repetitions", suite.REPETITIONS)}
                for job in self.jobs.values() for scenario in job["scenarios"]}
        coverage = {"complete": True, "accounted": True, "planned": 188, "covered": 188, "issues": [],
                    "unsupported": [], "unsupported_cells": [], "invalid_cells": [], "unaccounted": [], "missing": []}
        with patch.object(suite, "verify", return_value=coverage), \
                patch.object(readiness.report, "measurements", return_value=rows), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(readiness.main([str(self.index)]), 0)
            self.assertEqual(json.loads(out.getvalue())["counts"]["timed"], 188)
            timed = json.loads(out.getvalue())
            self.assertLess(timed["equal_work"], 188)
            self.assertGreater(timed["equal_work"], 0)
            name = "raster/wcs/small/vu4"
            shared, supplemental = "raster/cog-export/small/vu4", "raster/wcs/small/vu1"
            coverage.update(shared_raster_requests=[[shared, name]], supplemental_withheld_cells=[supplemental])
            coverage.update(complete=False, covered=187, missing=[name], invalid_cells=[name],
                            invalid_measurements={name: ["bad pixels"]}, supplemental_qualified_cells=[name])
            result = readiness.build(self.index)
            self.assertEqual(result["counts"]["timed"], 187)
            self.assertEqual(result["equal_work"], timed["equal_work"] - 3)
            self.assertIn("cautions", result["cells"][shared])
            self.assertIn("cautions", result["cells"][supplemental])
            self.assertEqual(result["cells"][name]["status"], "invalid")
            self.assertEqual(readiness.main([str(self.index)]), 1)

    def test_cli_rejects_saved_summaries_and_missing_archives(self):
        self.index.write_text(json.dumps({"complete": True, "covered": 188, "issues": []}))
        for path in (self.index, self.index.with_name("absent.json")):
            with self.subTest(path=path), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(readiness.main([str(path)]), 1)
                result = json.loads(out.getvalue())
                self.assertEqual(result["counts"]["missing"], 188)
                self.assertEqual(len(result["cells"]), 188)
                self.assertTrue(result["issues"])
