"""Lookup rows count only with checked features, and a ledger or Markdown file only says what its report says."""

import json
import re
import runpy
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
from benchmark_remote_k6 import READ_ONLY, SUPPORT_SCRIPTS
from feature_contract import GEOSERVER_EXTRA_JAVA_OPTS
from geoserver_options import has_lookup_options, with_lookup_options
from ledger_record import render_markdown, require_ledger_record
from lookup_rows import SHARE, lookup_lines, require_checked_lookups
from point_query_evidence import SMALL
from test_error_budget import LEDGER, REPORT, summary

TRACK = "wms-getfeatureinfo"
COUNTED = {"verified_table_total_reuse": {"tier": "baseline", "reason": None, "count_policies": {}}}
PINNED = {**COUNTED, "tests": {TRACK: {"point_query_env": {"GEOBENCH_POINT_FIXTURE_SHA256": SMALL}}}}
UNPINNED = {**COUNTED, "tests": {TRACK: {"point_query_env": {"GEOBENCH_POINT_FIXTURE_SHA256": None}}}}
PUBLISHER = runpy.run_path(str(ROOT / "scripts/publish-results.py"))


def report(metadata=PINNED, competitor="geoserver", shares=(0.0, 0.0), rates=(100.0, 90.0)):
    rows = [{"rps": rate, **({} if share is None else {SHARE: share})} for rate, share in zip(rates, shares, strict=True)]
    return {"runs": 1, "run_metadata": metadata, "invalid_rows": [], "unsupported_cells": [], "timestamp": None, "dataset": "small",
            "results": {server: {TRACK: {"small": row}} for server, row in zip(("honua", competitor), rows, strict=True)}}


def ledger_of(source, threshold=0.02, baseline="honua", competitors=None):
    rows = LEDGER["compare_report"](Path("results/run/report.json"), source, baseline, competitors, threshold, True)
    metadata = {"generated_at": "2026-12-24T00:00:00+00:00", "baseline": baseline, "competitors": competitors, "near_tie_threshold": threshold,
                "include_wins": True, "dedupe": "all", "max_markdown_rows": 100, "reports": ["results/run/report.json"]}
    return json.loads(json.dumps({**LEDGER["ledger_record"](metadata, rows, []), "superseded_runs": []}))


class LookupRowTests(unittest.TestCase):
    def test_a_row_without_checked_or_found_features_has_no_winner(self):
        cases = ((None, report()), ("features not checked", report(UNPINNED)), ("features not checked for qgis", report(competitor="qgis")),
                 ("no record of the empty answers of honua", report(shares=(None, 0.0))),
                 ("geoserver 0.00%, honua 100.00%", report(shares=(1.0, 0.0))), ("geoserver 0.10%", report(shares=(0.0, 0.001))))
        for reason, source in cases:
            for rates in ((100.0, 90.0), (90.0, 100.0)):
                source["results"]["honua"][TRACK]["small"]["rps"] = rates[0]
                next(tests for name, tests in source["results"].items() if name != "honua")[TRACK]["small"]["rps"] = rates[1]
                row, = (row for row in ledger_of(source)["rows"] if row["metric"] == "rps")
                with self.subTest(reason=reason, rates=rates):
                    self.assertEqual("diagnostic" if reason else "win" if rates[0] > rates[1] else "loss", row["status"])
                    self.assertIn(reason or "", row["notes"] or "")

    def test_the_report_shows_the_share_and_the_publisher_needs_the_pin(self):
        self.assertIn("- `wms-getfeatureinfo/small`: geoserver 0.00%, honua 0.00%", lookup_lines(report()["results"], PINNED))
        self.assertIn("features not checked", "\n".join(lookup_lines(report()["results"], UNPINNED)))
        require_checked_lookups(PINNED)
        require_checked_lookups({"tests": {"wmts": {}}})
        with self.assertRaisesRegex(ValueError, "features not checked in wms-getfeatureinfo"):
            require_checked_lookups(UNPINNED)

    def test_the_share_comes_from_the_k6_summary(self):
        raw = summary(scenarios=["small"], tag_key="bbox_size")
        raw["metrics"]["empty_answers{bbox_size:small}"] = {"value": 0.25, "passes": 25, "fails": 75}
        rows, _ = REPORT["parse_k6_summary"](raw, TRACK, {"tests": {TRACK: {"scenario_duration_seconds": 100}}})
        self.assertEqual(0.25, rows["small"][SHARE])
        worst = {"honua": {TRACK: {"small": {"run1": {"rps": 1.0, SHARE: 0.0}, "run2": {"rps": 1.0, SHARE: 0.25}}}}}
        self.assertEqual(0.25, REPORT["aggregate_runs"](worst)["honua"][TRACK]["small"][SHARE])


class ScriptTests(unittest.TestCase):
    def test_a_remote_generator_receives_every_imported_script(self):
        folder = ROOT / "src/tests"
        campaign = runpy.run_path(str(ROOT / "scripts/run-feature-campaign.py"))
        support = [f"{name}.js" for name in SUPPORT_SCRIPTS]
        sent = [[f"{track}.js", *support] for track in READ_ONLY] + [campaign["k6_script_files"](name) for name in ("wms", "ogcapi")]
        for names in sent:
            for name in names:
                imported = set(re.findall(r"""from ["']\./([\w-]+\.js)["']""", (folder / name).read_text()))
                with self.subTest(entry=names[0], script=name):
                    self.assertEqual(set(), imported - set(names))
                    self.assertTrue((folder / name).is_file())


class LedgerSettingTests(unittest.TestCase):
    def test_a_ledger_cannot_choose_what_counts_as_a_loss(self):
        source = report(rates=(90.0, 100.0))
        ledger = ledger_of(source)
        self.assertEqual({"loss": 1}, ledger["summary"])
        require_ledger_record(ledger, source, "run")
        require_ledger_record(ledger_of(source, competitors=["geoserver"]), source, "run")
        for problem, settings in (("threshold of 0.02", {"threshold": 1000}), ("every other server", {"competitors": ["qgis"]}),
                                  ("must compare honua", {"baseline": "geoserver"})):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, problem):
                require_ledger_record(ledger_of(source, **settings), source, "run")

    def test_markdown_must_be_the_rendered_json(self):
        ledger = ledger_of(report(rates=(90.0, 100.0)))
        markdown = render_markdown(ledger)
        self.assertIn("| loss ", markdown)
        PUBLISHER["require_rendered"]("loss-ledger.md", {"loss-ledger.md": markdown.encode()}, markdown)
        with self.assertRaisesRegex(ValueError, "loss-ledger.md differs"):
            PUBLISHER["require_rendered"]("loss-ledger.md", {"loss-ledger.md": markdown.replace("| loss ", "| win  ").encode()}, markdown)
        with self.assertRaisesRegex(ValueError, "needs loss-ledger.json"):
            PUBLISHER["check_packaged_ledger"]({"loss-ledger.md": b""}, "run")

    def test_a_truncated_table_says_so(self):
        ledger = ledger_of(report(rates=(90.0, 100.0)))
        ledger["metadata"]["max_markdown_rows"] = 0
        self.assertIn("The table shows 0 of 1 rows", render_markdown(ledger))


class GeoServerOptionTests(unittest.TestCase):
    def test_the_harness_adds_the_options_once_and_refuses_another_value(self):
        complete = with_lookup_options(GEOSERVER_EXTRA_JAVA_OPTS)
        self.assertTrue(complete.startswith(GEOSERVER_EXTRA_JAVA_OPTS))
        self.assertEqual(complete, with_lookup_options(complete))
        self.assertEqual((True, False), (has_lookup_options(complete), has_lookup_options(GEOSERVER_EXTRA_JAVA_OPTS)))
        for option in ("minBuffer=10", "minBuffer", "render.enabled=true", '"minBuffer=10"'):
            conflicting = f"{complete} -Dorg.geoserver.wms.featureinfo.{option}".replace('.featureinfo."', '.featureinfo.')
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "require"):
                with_lookup_options(conflicting)
            self.assertFalse(has_lookup_options(conflicting))

    def test_the_runner_exports_the_options_or_stops(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        start = script.index('GEOSERVER_EXTRA_JAVA_OPTS="$(')
        block = script[start:script.index("\n\n", start)]

        def run(options):
            return subprocess.run(["bash", "-c", f'set -e\nSCRIPT_DIR={ROOT}/scripts\n{block}\nprintenv GEOSERVER_EXTRA_JAVA_OPTS'],
                                  env={"PATH": "/usr/bin:/bin", "GEOSERVER_EXTRA_JAVA_OPTS": options}, capture_output=True, text=True, check=False)

        self.assertEqual(with_lookup_options("-Xmx1g"), run("-Xmx1g").stdout.strip())
        self.assertEqual(with_lookup_options(GEOSERVER_EXTRA_JAVA_OPTS), run("").stdout.strip())
        self.assertEqual(1, run("-Dorg.geoserver.wms.featureinfo.minBuffer=5").returncode)


if __name__ == "__main__":
    unittest.main()
