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
import table_total_evidence as evidence
from benchmark_config import CACHE_ASSISTED, REMEMBERED_TOTALS_REASON
from feature_contract import CACHE_ASSISTED_PROFILES, HONUA_PROFILES, honua_planner_settings
from feature_sql_evidence import executed_statements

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


BASELINE = {"tier": "baseline", "reason": None}
ASSISTED = {"tier": CACHE_ASSISTED, "reason": REMEMBERED_TOTALS_REASON}
CAPTURED = list(executed_statements((ROOT / "tests/fixtures/honua-remembered-totals.log").read_text()))
COUNT = 'SELECT COUNT(*)::bigint FROM "public"."bench_points"'
METADATA = {"servers": ["honua", "geoserver"], "tests": {"pagination": {"cache_tier": "baseline", "selected_scenarios": ["shallow", "deep"]}},
            "server_tuning": {"honua": {"reuse_table_totals": False, "max_connection_pool_size": 2}}}


def line(pid, text):
    return f"2026-12-23 12:00:00.000 UTC [{pid}] LOG:  {text}\n"


def executed(sql, pid=50):
    return line(pid, "duration: 1.0 ms  execute <unnamed>: " + sql.replace("\n", "\n\t"))


def probe_log(routes, requests=4, statements=lambda route, number: executed(COUNT)):
    """Derived from the server source, not captured from a probe of a running server."""
    return "".join(line(9, f"geobench table total probe {route} request {number}") + statements(route, number)
                   for route in routes for number in range(1, requests + 1)) + line(9, "geobench table total probe end/end request 0")


class RunEvidence:
    """The receipts that one benchmark run leaves behind."""

    def write(self, *, reuse=False, metadata=METADATA, log=None, **receipt):
        routes = evidence.required_routes(metadata)
        for name, data in (("benchmark-metadata.json", metadata),
                           (evidence.RUNTIME, {"services": {"honua": {"image_id": "sha256:a", "reuse_table_totals": reuse}}}),
                           (evidence.PROBE_RECEIPT, {"routes": routes, "requests_per_route": 4, "honua_image_id": "sha256:a", **receipt})):
            (self.root / name).write_text(json.dumps(data))
        (self.root / evidence.PROBE_LOG).write_text(probe_log(routes) if log is None else log)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def reason(self, metadata=METADATA):
        found = evidence.verify(self.root, metadata)
        self.assertEqual("unverified", found["tier"])
        return found["reason"]


class ReceiptTests(RunEvidence, unittest.TestCase):
    def test_only_a_matching_receipt_and_probe_show_a_baseline_run(self):
        self.write()
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))
        # A Compose override can replace the requested value.
        self.write(reuse=True)
        self.assertIn("requested table total reuse False but the Honua container received True", self.reason())
        self.write(reuse=None)
        self.assertIn("does not show", self.reason())
        requested = copy.deepcopy(METADATA)
        requested["server_tuning"]["honua"]["reuse_table_totals"] = True
        self.write(reuse=True, metadata=requested)
        self.assertEqual(ASSISTED, evidence.verify(self.root, requested))
        self.write(metadata=requested)
        self.assertIn("container received False", self.reason(requested))
        for changed in ({"routes": ["pagination/shallow"]}, {"requests_per_route": 2}, {"honua_image_id": "sha256:b"}):
            self.write(**changed)
            self.reason()
        for name in (evidence.RUNTIME, evidence.PROBE_RECEIPT, evidence.PROBE_LOG):
            self.write()
            (self.root / name).unlink()
            self.assertIn(name, self.reason())

    def test_probe_fails_an_image_that_ignores_the_setting(self):
        routes = evidence.required_routes(METADATA)
        lookup, _, store, page, _ = CAPTURED
        for name, statements in {
            "lookup": lambda route, number: executed(lookup),
            "page": lambda route, number: executed(COUNT) + executed(page),
            "store": lambda route, number: executed(COUNT) + (executed(store) if number == 1 else ""),
            "upper case": lambda route, number: executed(COUNT) + executed("SELECT CURRENT_SETTING('HONUA.TABLE_TOTAL_1')"),
        }.items():
            with self.subTest(name=name):
                self.write(log=probe_log(routes, statements=statements))
                self.assertIn("must not reuse totals", self.reason())

    def test_probe_needs_a_source_count_for_every_request_and_a_repeated_session(self):
        routes = evidence.required_routes(METADATA)
        filtered = executed(COUNT + ' WHERE "category" = $1')
        for skipped in range(1, 5):
            self.write(log=probe_log(routes, statements=lambda route, n, skipped=skipped: filtered if n == skipped else executed(COUNT) * 2))
            self.assertIn(f"request {skipped} returned a total without a source count", self.reason())
        self.write(log=probe_log(routes, statements=lambda route, n: executed(COUNT, pid=50 + n)))
        self.assertIn("No database session answered", self.reason())
        complete = probe_log(routes)
        for log in ("", complete.replace(" request 3\n", " request 2\n"), complete[:complete.rindex("2026")], probe_log(routes[:1])):
            self.write(log=log)
            self.assertIn("does not hold every planned request", self.reason())

    def test_every_measured_total_is_probed(self):
        def routes(**tests):
            return evidence.required_routes({"tests": {name.replace("_", "-"): entry for name, entry in tests.items()}})

        self.assertEqual(["pagination/shallow", "pagination/deep"], evidence.required_routes(METADATA))
        self.assertEqual(["pagination/deep", "wfs-getfeature/base"],
                         routes(pagination={"selected_scenarios": ["deep"]}, wfs_getfeature={"selected_scenarios": ["small", "base"]}))
        self.assertEqual(["pagination/shallow"], routes(wms_getmap={}))
        for tests in ({"pagination": {}}, {"wfs_getfeature": {}}):
            with self.assertRaises(ValueError):
                routes(**tests)
        self.assertEqual("not_applicable", evidence.verify(self.root, {**METADATA, "tests": {"wmts": {}, "wcs": {}}})["tier"])
        self.assertEqual("unverified", evidence.verify(self.root, {**METADATA, "tests": {"wmts": {}, "wms-getmap": {}}})["tier"])

    def test_resume_needs_the_same_setting_and_proven_results(self):
        self.assertIsNone(evidence.check_resume(self.root, False))
        (self.root / "honua-pagination-run1.json").write_text("{}")
        self.write()
        self.assertEqual("sha256:a", evidence.check_resume(self.root, False))
        with self.assertRaisesRegex(ValueError, "fresh result directory"):
            evidence.check_resume(self.root, True)
        self.write(reuse=True)
        with self.assertRaisesRegex(ValueError, "cannot be resumed"):
            evidence.check_resume(self.root, False)
        self.write(log="")
        with self.assertRaisesRegex(ValueError, "cannot be resumed"):
            evidence.check_resume(self.root, False)

    def probe(self, *, statements=lambda route, number: executed(COUNT), restored="-1", **options):
        calls, log = [], []
        state = {"threshold": "-1", "shown": 0}

        def run(*args, **_):
            calls.append(args)
            if args[:2] == ("docker", "compose"):
                return "database"
            if args[:2] == ("docker", "logs"):
                return "".join(log)
            if args[-1].startswith("SHOW"):
                state["shown"] += 1
                return "-1" if state["shown"] == 1 else restored
            mark = re.search(r"'(geobench table total probe (\S+) request (\d+))'", args[-1])
            if mark:
                log.append(line(9, mark[1]))
                state["request"] = mark[2], int(mark[3])
            return ""

        with patch.object(evidence, "run", run), patch.object(evidence, "fetch", lambda url: log.append(statements(*state["request"]))):
            try:
                evidence.probe(self.root, METADATA, **options)
            finally:
                self.calls = calls
        return calls

    def test_probe_traces_each_request_and_restores_logging(self):
        self.write()
        (self.root / evidence.PROBE_RECEIPT).unlink()
        calls = [args[-1] for args in self.probe()]
        self.assertLess(calls.index("ALTER SYSTEM SET log_min_duration_statement=0"),
                        calls.index("ALTER SYSTEM SET log_min_duration_statement='-1'"))
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))
        urls = json.loads((self.root / evidence.PROBE_RECEIPT).read_text())["urls"]
        self.assertIn("offset=90000", urls["pagination/deep"])

    def test_probe_stops_the_run_on_any_gap(self):
        self.write()
        with self.assertRaisesRegex(ValueError, "without a source count"):
            self.probe(statements=lambda route, number: "")
        self.assertIn("ALTER SYSTEM SET log_min_duration_statement='-1'", [args[-1] for args in self.calls])
        with self.assertRaisesRegex(ValueError, "not restored"):
            self.probe(restored="0")
        with self.assertRaisesRegex(ValueError, "another image"):
            self.probe(resumed_image="sha256:b")
        self.write(reuse=True)
        with self.assertRaisesRegex(ValueError, "container received True"):
            self.probe()

    def test_runner_checks_before_metadata_and_probes_before_load(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        order = [script.index(text) for text in ("table_total_evidence.py\" check-resume", "\nwrite_run_metadata\n", "capture-runtime.py\" --server",
                                                 "table_total_evidence.py\" probe", "[3/4] Running benchmarks")]
        self.assertEqual(sorted(order), order)
        database = (ROOT / "docker-compose.yml").read_text().partition("  postgis-honua:")[2].partition("  postgis-geoserver:")[0]
        # A command-line value would override ALTER SYSTEM.
        self.assertNotIn('"log_min_duration_statement=', database)
        self.assertIn("init-logging.sh", database)


    def test_runner_sends_no_load_when_a_check_fails(self):
        stubs = {"curl": "", "jq": "echo pgdata-honua",
                 "docker": 'case "$*" in *" k6 k6 run "*) echo load >> events; exit 1 ;; *" port "*) echo 0.0.0.0:39127 ;; esac',
                 "python3": """case "$*" in
                     *table_total_evidence.py*"$FAIL"*) echo "$FAIL" >> events; exit 1 ;;
                     *write_run_metadata*|"- "*) echo metadata >> events ;;
                 esac"""}
        for failing, expected in (("check-resume", ["check-resume"]), ("probe", ["metadata", "probe"]), ("nothing", ["metadata", "load"])):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / "scripts").mkdir()
                harness = root / "scripts/run-benchmark.sh"
                harness.write_bytes((ROOT / "scripts/run-benchmark.sh").read_bytes())
                for name, text in stubs.items():
                    (root / name).write_text("#!/bin/sh\n" + text + "\n")
                    (root / name).chmod(0o700)
                env = {"PATH": f"{root}:{os.defpath}", "SERVERS": "honua", "TESTS": "pagination", "RUNS": "1", "AUDIT_SHAPES": "0",
                       "RESULT_TIMESTAMP": "mock", "FAIL": failing}
                result = subprocess.run(["bash", harness], env=env, capture_output=True, text=True, timeout=30, check=False)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual(expected, (root / "events").read_text().split(), result.stdout + result.stderr)


class BenchmarkRunTests(RunEvidence, unittest.TestCase):
    def rows(self, honua, *, tier="baseline", found=None, test="pagination", errors=(0, 0)):
        report = {"runs": 5, "results": {"honua": {test: {"deep": {**honua, "error_rate_pct": errors[0]}}},
                                         "geoserver": {test: {"deep": {"rps": 50, "p95": 5, "error_rate_pct": errors[1]}}}},
                  "run_metadata": {"tests": {test: {"cache_tier": tier}},
                                   # What the run requested never decides the tier.
                                   "server_tuning": {"honua": {"reuse_table_totals": False}},
                                   **({"verified_table_total_reuse": found} if found else {})},
                  "response_shape_audits": {s: [{"suite": test, "request": "deep", "status": 200}]
                                            for s in ("honua", "geoserver")}}
        return LEDGER["compare_report"](Path("run/report.json"), report, "honua", None, 0.02, True)

    def test_ledger_never_lists_a_win_with_reuse_on(self):
        for tier, found in ((CACHE_ASSISTED, BASELINE), ("baseline", ASSISTED), (CACHE_ASSISTED, None)):
            rows = self.rows({"rps": 100, "p95": 1}, tier=tier, found=found, errors=(0, 4))
            self.assertEqual({("diagnostic", None, CACHE_ASSISTED, REMEMBERED_TOTALS_REASON)},
                             {(r["status"], r["winner"], r["cache_tier"], r["notes"]) for r in rows})
        self.assertEqual({"win", "near-tie"}, {r["status"] for r in self.rows({"rps": 100, "p95": 1}, found=BASELINE)})

    def test_ledger_never_lists_a_win_without_replayed_evidence(self):
        for found in (None, {"tier": "unverified", "reason": "probe failed"}):
            for test in ("pagination", "wms-getmap"):
                rows = self.rows({"rps": 100, "p95": 1}, found=found, test=test)
                self.assertEqual({("diagnostic", None, "unverified")}, {(r["status"], r["winner"], r["cache_tier"]) for r in rows})
            self.assertEqual({"loss"}, {r["status"] for r in self.rows({"rps": 10, "p95": 20}, found=found) if r["metric"] in ("rps", "p95")})
        self.assertIn("win", {r["status"] for r in self.rows({"rps": 100, "p95": 1}, test="wcs")})

    def test_ledger_keeps_losses_with_reuse_on(self):
        rows = [r for r in self.rows({"rps": 10, "p95": 20}, found=ASSISTED, errors=(3, 0)) if r["metric"] in ("rps", "p95", "error_rate_pct")]
        self.assertEqual([("loss", CACHE_ASSISTED, REMEMBERED_TOTALS_REASON)] * 3,
                         [(r["status"], r["cache_tier"], r["notes"]) for r in rows])

    def test_run_report_explains_the_tier(self):
        lines = []
        REPORT["add_cache_tier_section"](lines, {"tests": {"pagination": {"cache_tier": "baseline"}}, "verified_table_total_reuse": ASSISTED})
        self.assertIn(REMEMBERED_TOTALS_REASON, "\n".join(lines))

    def test_audit_rejects_reuse_in_a_baseline_result(self):
        for requested, actual, tier, expected in ((False, False, "baseline", 0), (True, True, CACHE_ASSISTED, 0), (True, True, "baseline", 1),
                                                  (False, False, CACHE_ASSISTED, 1), (False, True, "baseline", 1), (False, None, "baseline", 1)):
            metadata = copy.deepcopy(METADATA)
            metadata["tests"]["pagination"]["cache_tier"] = tier
            metadata["server_tuning"]["honua"]["reuse_table_totals"] = requested
            self.write(reuse=actual, metadata=metadata)
            findings = []
            AUDIT["audit_table_totals"](findings, self.root, metadata, ["honua"])
            self.assertEqual(["FAIL"] * expected, [severity for severity, _ in findings], (requested, actual, tier))
        self.assertIn("audit_table_totals(findings, results_dir, metadata, servers)", (ROOT / "scripts/audit-fairness.py").read_text())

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
