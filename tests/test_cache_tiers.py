"""Tile rows need matching cache tiers before a report names a winner."""

import re
import runpy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from benchmark_config import cache_tier_mismatch, tile_cache_tiers

LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
MISMATCH = "cache tier mismatch: warmed tile cache vs render per request"


class CacheTierTests(unittest.TestCase):
    def rows(self, test, tiers=None):
        entry = {"server_cache_tiers": tiers} if tiers else {}
        report = {"runs": 5, "results": {"honua": {test: {"z0": {"rps": 10, "p95": 20}}},
                                         "geoserver": {test: {"z0": {"rps": 100, "p95": 1}}}},
                  "run_metadata": {"tests": {test: entry}},
                  "response_shape_audits": {s: [{"suite": test, "request": "z0", "status": 200}]
                                            for s in ("honua", "geoserver")}}
        return LEDGER["compare_report"](Path("run/report.json"), report, "honua", None, 0.02, True)

    def test_declared_mismatch_has_no_winner(self):
        for test in ("wmts", "mvt-tiles"):
            for tiers in (tile_cache_tiers(test), None):
                rows = self.rows(test, tiers)
                self.assertEqual({(r["status"], r["winner"], r["competitor_advantage_pct"], r["notes"]) for r in rows},
                                 {("diagnostic", None, None, MISMATCH)})
                self.assertEqual(len(rows), 2)

    def test_matching_tiers_and_other_tracks_are_compared(self):
        cached = dict.fromkeys(("honua", "geoserver"), "warm_tile_cache")
        for test, tiers in (("wmts", cached), ("mvt-tiles", cached), ("wms-getmap", None)):
            self.assertEqual([r["status"] for r in self.rows(test, tiers) if r["metric"] != "support"], ["loss", "loss"])
        self.assertIsNone(cache_tier_mismatch(None))
        with self.assertRaisesRegex(ValueError, "Unknown tile cache tier"):
            cache_tier_mismatch({"honua": "other"})

    def test_run_report_explains_the_mismatch(self):
        lines = []
        REPORT["add_cache_tier_section"](lines, {"tests": {"wmts": {"server_cache_tiers": tile_cache_tiers("wmts")}}})
        self.assertIn(f"diagnostic only, {MISMATCH}", "\n".join(lines))

    def test_adapter_enables_geowebcache_only_for_tracks_declared_warm(self):
        setup = (ROOT / "adapters/geoserver/setup.sh").read_text()
        enabled = {name for name, body in re.findall(r'\*" ([\w-]+) "\*\)\n(.*?);;', setup, re.DOTALL)
                   if "ENABLE_GWC=1" in body}
        self.assertEqual(enabled, {"wmts", "mvt-tiles"})
        for track in enabled:
            self.assertEqual(tile_cache_tiers(track)["geoserver"], "warm_tile_cache")


if __name__ == "__main__":
    unittest.main()
