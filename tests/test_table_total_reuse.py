"""Baseline runs keep Honua's remembered table totals off. Other runs are never a win."""

import copy
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import feature_evidence
import full_suite_readiness
import full_suite_report
from benchmark_config import CACHE_ASSISTED, REMEMBERED_TOTALS_REASON
from feature_contract import CACHE_ASSISTED_PROFILES, HONUA_PROFILES, honua_planner_settings

SETTING = "Database__ReuseTableTotals"
LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
AUDIT = runpy.run_path(str(ROOT / "scripts/audit-fairness.py"))


class ProfileTests(unittest.TestCase):
    def test_only_the_named_profiles_turn_reuse_on(self):
        self.assertEqual({"remembered-totals": "baseline", "automatic-bounded-remembered-totals": "automatic-bounded"},
                         CACHE_ASSISTED_PROFILES)
        for name, options in HONUA_PROFILES.items():
            self.assertEqual("true" if name in CACHE_ASSISTED_PROFILES else "false", options[SETTING], name)
        for name, base in CACHE_ASSISTED_PROFILES.items():
            self.assertEqual({**HONUA_PROFILES[base], SETTING: "true"}, HONUA_PROFILES[name])
            self.assertEqual(honua_planner_settings(base), honua_planner_settings(name))

    def test_compose_and_system_card_default_to_off(self):
        self.assertIn(f'{SETTING}: "${{HONUA_REUSE_TABLE_TOTALS:-false}}"', (ROOT / "docker-compose.yml").read_text())
        self.assertIs(json.loads((ROOT / "system-cards/honua.json").read_text())["tableTotalReuseEnabled"], False)

    def test_feature_report_declares_the_tier_on_every_row(self):
        manifest = {"mode": "diagnostic", "profile": "source", "repetitions": 1, "servers": ["honua", "geoserver"],
                    "scenarios": ["page"], "binding": "test", "corpus": {}}
        row = {"throughput": 1, "latency_ms": {"p50": 1, "p95": 1, "p99": 1}, "counts": {}}
        attempts = [{"id": s, "server": s, "repetition": 1, "status": "passed", "rows": {"page": row}} for s in manifest["servers"]]
        for profile in ("baseline", *CACHE_ASSISTED_PROFILES):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temp:
                feature_evidence.report(temp, {**manifest, "honua_profile": profile}, copy.deepcopy(attempts))
                saved = json.loads((Path(temp) / "report.json").read_text())
                text = (Path(temp) / "report.md").read_text()
                rows = [saved, *saved["scenarios"]["page"].values(), *saved["paired_ratios"]]
                self.assertEqual(4, len(rows))
                for entry in rows:
                    if profile == "baseline":
                        self.assertNotIn("cache_tier", entry)
                    else:
                        self.assertEqual((CACHE_ASSISTED, REMEMBERED_TOTALS_REASON), (entry["cache_tier"], entry["cache_tier_reason"]))
                self.assertEqual(profile != "baseline", REMEMBERED_TOTALS_REASON in text)


class FullSuiteTests(unittest.TestCase):
    def test_review_excludes_assisted_feature_rows_from_equal_work(self):
        names = ("feature-ogc/page-deep", "feature-gsr/page-deep", "benchmark-pagination/deep")
        for profile, marked in (("automatic-bounded", 0), ("automatic-bounded-remembered-totals", 2)):
            with self.subTest(profile=profile), patch.dict(full_suite_report.suite.PLAN["feature"], {"honua_profile": profile}):
                cells = {name: {"status": "timed"} for name in names}
                full_suite_readiness.flag_comparability(cells, {})
                self.assertEqual([REMEMBERED_TOTALS_REASON] * marked,
                                 [row["diagnostic_reason"] for row in cells.values() if "diagnostic_reason" in row])
                tiers = [full_suite_report.cache_tier(name.split("/")[0]) for name in names]
                self.assertEqual([CACHE_ASSISTED if marked else "baseline"] * 2 + ["baseline"], tiers)
                lines = full_suite_report.table_lines({names[0]: {"status": "withheld", "clients": 1, "reason": "x", "cache_tier": tiers[0]}})
                self.assertEqual(bool(marked), any("Cache-assisted" in line for line in lines))

    def test_plan_pins_the_setting(self):
        for job in full_suite_report.suite.inventory()["jobs"]:
            if job["id"].startswith("benchmark-"):
                self.assertEqual("false", job["env"]["HONUA_REUSE_TABLE_TOTALS"])


class BenchmarkRunTests(unittest.TestCase):
    def rows(self, honua, *, tier=CACHE_ASSISTED, tuning=True, errors=(0, 0)):
        report = {"runs": 5, "results": {"honua": {"pagination": {"deep": {**honua, "error_rate_pct": errors[0]}}},
                                         "geoserver": {"pagination": {"deep": {"rps": 50, "p95": 5, "error_rate_pct": errors[1]}}}},
                  "run_metadata": {"tests": {"pagination": {"cache_tier": tier}},
                                   "server_tuning": {"honua": {"reuse_table_totals": tuning}}},
                  "response_shape_audits": {s: [{"suite": "pagination", "request": "deep", "status": 200}]
                                            for s in ("honua", "geoserver")}}
        return LEDGER["compare_report"](Path("run/report.json"), report, "honua", None, 0.02, True)

    def test_ledger_never_lists_a_win_with_reuse_on(self):
        for tier, tuning in ((CACHE_ASSISTED, True), ("baseline", True), (CACHE_ASSISTED, False)):
            rows = self.rows({"rps": 100, "p95": 1}, tier=tier, tuning=tuning, errors=(0, 4))
            self.assertEqual({("diagnostic", None, CACHE_ASSISTED, REMEMBERED_TOTALS_REASON)},
                             {(r["status"], r["winner"], r["cache_tier"], r["notes"]) for r in rows})
        self.assertEqual({"win", "near-tie"}, {r["status"] for r in self.rows({"rps": 100, "p95": 1}, tier="baseline", tuning=False)})

    def test_ledger_keeps_losses_with_reuse_on(self):
        rows = [r for r in self.rows({"rps": 10, "p95": 20}, errors=(3, 0)) if r["metric"] in ("rps", "p95", "error_rate_pct")]
        self.assertEqual([("loss", CACHE_ASSISTED, REMEMBERED_TOTALS_REASON)] * 3,
                         [(r["status"], r["cache_tier"], r["notes"]) for r in rows])

    def test_run_report_explains_the_tier(self):
        lines = []
        REPORT["add_cache_tier_section"](lines, {"tests": {"pagination": {"cache_tier": CACHE_ASSISTED,
                                                                         "cache_tier_reason": REMEMBERED_TOTALS_REASON}}})
        self.assertIn(REMEMBERED_TOTALS_REASON, "\n".join(lines))

    def test_audit_rejects_reuse_in_a_baseline_result(self):
        for tuning, tier, expected in ((True, "baseline", "FAIL"), (True, CACHE_ASSISTED, None),
                                       (False, "baseline", None), (None, "baseline", "WARN")):
            findings = []
            honua = {} if tuning is None else {"reuse_table_totals": tuning}
            AUDIT["audit_metadata"](findings, {"default_cache_tier": tier, "server_tuning": {"honua": {"max_concurrent_queries": 6, **honua}}},
                                    ["honua"], type("Args", (), {"min_runs": 1, "allow_adaptive": False, "strict_equal_db_budget": True}))
            levels = [f.severity if hasattr(f, "severity") else f["severity"] if isinstance(f, dict) else f[0]
                      for f in findings if "table total" in str(f)]
            self.assertEqual([expected] if expected else [], levels)

    def test_runner_records_the_setting_and_its_tier(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        body = script[script.index("write_run_metadata() {"):script.index("# ─── Main loop")]
        setup = re.search(r"# Remembered table totals.*?\nesac\n", script, re.DOTALL)[0]
        for value, tier in (("", "baseline"), ("false", "baseline"), ("true", CACHE_ASSISTED), ("yes", None)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                program = (f'set -eu\nPROJECT_DIR={ROOT}\nSCRIPT_DIR={ROOT}/scripts\nRESULTS_DIR={temp}\n'
                           'SERVERS=(honua)\nTESTS=(pagination wmts)\nRUNS=1\nAUDIT_SHAPES=0\nDIAGNOSTICS=0\n'
                           'RESUME_EXISTING=0\nCACHE_TIER_DEFAULT=baseline\n'
                           'WMTS_CACHE_TIER=native_tile_delivery\nWMTS_CACHE_POLICY=warm\nRASTER_WINDOW_MODE=moving\n'
                           f'{setup}\n{body}\nwrite_run_metadata\ncopy_system_cards\n')
                env = {k: v for k, v in os.environ.items() if k != "HONUA_REUSE_TABLE_TOTALS"}
                if value:
                    env["HONUA_REUSE_TABLE_TOTALS"] = value
                result = subprocess.run(["bash", "-c", program], env=env, capture_output=True, text=True, check=False)
                if tier is None:
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("HONUA_REUSE_TABLE_TOTALS", result.stderr)
                    continue
                self.assertEqual(0, result.returncode, result.stderr)
                metadata = json.loads((Path(temp) / "benchmark-metadata.json").read_text())
                reuse = value == "true"
                self.assertIs(metadata["server_tuning"]["honua"]["reuse_table_totals"], reuse)
                self.assertEqual(tier, metadata["tests"]["pagination"]["cache_tier"])
                self.assertEqual(REMEMBERED_TOTALS_REASON if reuse else None, metadata["tests"]["pagination"].get("cache_tier_reason"))
                self.assertEqual("native_tile_delivery", metadata["tests"]["wmts"]["cache_tier"])
                card = json.loads((Path(temp) / "system-cards/honua.json").read_text())
                self.assertIs(card["tableTotalReuseEnabled"], reuse)


if __name__ == "__main__":
    unittest.main()
