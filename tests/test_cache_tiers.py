"""Tile rows need matching cache tiers before a report names a winner."""

import base64
import json
import re
import runpy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from benchmark_config import cache_tier_mismatch, tile_cache_tiers

LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
# A pair that response headers can confirm. The current plan declares no such pair.
CONFIRMED = {"honua": "render_per_request", "geoserver": "warm_tile_cache"}
MISMATCH = "cache tier mismatch: warmed tile cache vs render per request"


class CacheTierTests(unittest.TestCase):
    def rows(self, test, tiers=None, declared=None, errors=(0, 0), honua=(10, 20)):
        entry = {"server_cache_tiers": declared} if declared else {}
        report = {"runs": 5, "invalid_rows": [], "results": {"honua": {test: {"z0": {"rps": honua[0], "p95": honua[1], "error_rate_pct": errors[0]}}},
                                         "geoserver": {test: {"z0": {"rps": 100, "p95": 1, "error_rate_pct": errors[1]}}}},
                  "run_metadata": {"tests": {test: entry}, "confirmed_tile_cache_tiers": {test: tiers} if tiers else {}},
                  "response_shape_audits": {s: [{"suite": test, "request": "z0", "status": 200}]
                                            for s in ("honua", "geoserver")}}
        return LEDGER["compare_report"](Path("run/report.json"), report, "honua", None, 0.02, True)

    def test_declared_mismatch_has_no_winner(self):
        for test in ("wmts", "mvt-tiles"):
            rows = [r for r in self.rows(test, CONFIRMED) if r["metric"] != "error_rate_pct"]
            self.assertEqual({(r["status"], r["winner"], r["competitor_advantage_pct"], r["notes"]) for r in rows},
                             {("diagnostic", None, None, MISMATCH)})
            self.assertEqual(len(rows), 2)

    def test_errors_are_losses_even_when_cache_tiers_differ(self):
        for test in ("wmts", "mvt-tiles"):
            row, = [r for r in self.rows(test, CONFIRMED, errors=(40, 0)) if r["metric"] == "error_rate_pct"]
            self.assertEqual((row["status"], row["winner"], row["baseline_value"], row["notes"]),
                             ("loss", "geoserver", 40, None))

    def test_unverified_tiers_never_exclude_a_loss(self):
        for declared in (None, tile_cache_tiers("wmts")):
            rows = [r for r in self.rows("wmts", declared=declared) if r["metric"] in ("rps", "p95")]
            self.assertEqual([r["status"] for r in rows], ["loss", "loss"])

    def test_a_lead_without_confirmed_tiers_is_not_a_win(self):
        warm, render, silent = "warm_tile_cache", "render_per_request", "no_hit_observed"
        for tiers in (None, {}, {"honua": render}, {"geoserver": warm}, {"honua": silent, "geoserver": warm},
                      {"honua": warm, "geoserver": silent}):
            for test in ("wmts", "mvt-tiles"):
                for lead in ((900, 0.1), (100, 1)):
                    rows = [r for r in self.rows(test, tiers, declared=CONFIRMED, honua=lead) if r["metric"] != "error_rate_pct"]
                    self.assertEqual([("diagnostic", None)] * 2, [(r["status"], r["winner"]) for r in rows], (test, tiers, lead))
                    self.assertIn("tier unconfirmed", rows[0]["notes"])
                # GeoServer keeps its lead whichever tier is missing.
                self.assertEqual(["loss"] * 2, [r["status"] for r in self.rows(test, tiers) if r["metric"] in ("rps", "p95")])
        both = dict.fromkeys(("honua", "geoserver"), warm)
        self.assertEqual({"win"}, {r["status"] for r in self.rows("wmts", both, honua=(900, 0.1)) if r["metric"] in ("rps", "p95")})

    def test_reports_written_under_the_old_header_rule_are_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            header = {"server": "honua", "track": "wmts", "product": "z0", "scenario": "z0_tile", "gwc": ""}
            for cache in ("", "HIT"):
                info = base64.b64encode(json.dumps({**header, "cache": cache}).encode()).decode()
                (Path(tmp) / "honua-wmts-run1.log").write_text(f"TILE_SAMPLE {info} {'0' * 64}\n")
                for tier in ("render_per_request", "no_hit_observed"):
                    metadata = {"tests": {"wmts": {"server_cache_tiers": {"honua": tier}}}}
                    found = REPORT["verified_tile_cache_tiers"](tmp, metadata, {"honua": {"wmts": {"z0": {}}}}, 1)
                    self.assertEqual({"wmts": {"honua": tier}} if (cache, tier) == ("", "no_hit_observed") else {}, found)
        ledger = (ROOT / "scripts/generate-loss-ledger.py").read_text()
        self.assertNotIn('"verified_tile_cache_tiers"', ledger)

    def test_a_server_without_cache_headers_keeps_its_losses(self):
        for test in ("wmts", "mvt-tiles"):
            tiers = tile_cache_tiers(test)
            self.assertEqual("no_hit_observed", tiers["honua"])
            self.assertIsNone(cache_tier_mismatch(tiers))
            rows = [r for r in self.rows(test, tiers) if r["metric"] in ("rps", "p95")]
            self.assertEqual([("loss", "geoserver")] * 2, [(r["status"], r["winner"]) for r in rows])
            for lead in ((900, 0.1), (100, 1)):
                self.assertEqual({("diagnostic", None)}, {(r["status"], r["winner"]) for r in self.rows(test, tiers, honua=lead)
                                                          if r["metric"] != "error_rate_pct"})
            lines = []
            REPORT["add_cache_tier_section"](lines, {"tests": {test: {"server_cache_tiers": tiers}},
                                                     "confirmed_tile_cache_tiers": {test: tiers}})
            self.assertIn("no cache hit observed for honua", "\n".join(lines))
        ledger = (ROOT / "scripts/generate-loss-ledger.py").read_text()
        self.assertNotIn("confirmed by sampled response headers", ledger)

    def test_matching_tiers_and_other_tracks_are_compared(self):
        cached = dict.fromkeys(("honua", "geoserver"), "warm_tile_cache")
        for test, tiers in (("wmts", cached), ("mvt-tiles", cached), ("wms-getmap", None)):
            self.assertEqual([r["status"] for r in self.rows(test, tiers) if r["metric"] in ("rps", "p95")],
                             ["loss", "loss"])
        self.assertIsNone(cache_tier_mismatch(None))
        with self.assertRaisesRegex(ValueError, "Unknown tile cache tier"):
            cache_tier_mismatch({"honua": "other"})

    def test_run_report_explains_the_mismatch(self):
        tiers = CONFIRMED
        metadata = {"tests": {"wmts": {"server_cache_tiers": tiers}}}
        for verified, expected in (({"wmts": tiers}, f"diagnostic only, {MISMATCH}"),
                                   ({"wmts": {"honua": tiers["honua"]}}, "cache tier unknown for geoserver"),
                                   ({}, "cache tier unknown for geoserver, honua")):
            lines = []
            REPORT["add_cache_tier_section"](lines, {**metadata, "confirmed_tile_cache_tiers": verified})
            self.assertIn(expected, "\n".join(lines))
            self.assertEqual(MISMATCH in "\n".join(lines), verified == {"wmts": tiers})

    def test_run_report_verifies_declared_tiers_against_every_log(self):
        tiers = tile_cache_tiers("wmts")
        metadata = {"tests": {"wmts": {"server_cache_tiers": tiers}, "wms-getmap": {}}}
        results = {s: {"wmts": {"z0": {}}} for s in tiers}

        def log(server, run, **headers):
            header = {"server": server, "track": "wmts", "product": "z0", "scenario": "z0_tile", "gwc": "", **headers}
            info = base64.b64encode(json.dumps(header).encode()).decode()
            (Path(tmp) / f"{server}-wmts-run{run}.log").write_text(f"TILE_SAMPLE {info} {'0' * 64}\n")

        with tempfile.TemporaryDirectory() as tmp:
            def verified():
                return REPORT["verified_tile_cache_tiers"](tmp, metadata, results, 2)

            self.assertEqual(verified(), {})
            for run in (1, 2):
                log("honua", run)
                log("geoserver", run, gwc="HIT")
            self.assertEqual(verified(), {"wmts": tiers})
            log("geoserver", 2, gwc="MISS")
            self.assertEqual(verified(), {"wmts": {"honua": "no_hit_observed"}})
            log("honua", 1, age="3")
            self.assertEqual(verified(), {})

    def test_adapter_enables_geowebcache_only_for_tracks_declared_warm(self):
        setup = (ROOT / "adapters/geoserver/setup.sh").read_text()
        enabled = {name for name, body in re.findall(r'\*" ([\w-]+) "\*\)\n(.*?);;', setup, re.DOTALL)
                   if "ENABLE_GWC=1" in body}
        self.assertEqual(enabled, {"wmts", "mvt-tiles"})
        for track in enabled:
            self.assertEqual(tile_cache_tiers(track)["geoserver"], "warm_tile_cache")


if __name__ == "__main__":
    unittest.main()
