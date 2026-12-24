"""Keep the complex OGC database profile explicit from command to review table."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite as suite
import full_suite_plan
import full_suite_report as report
from feature_runtime import validate_ogc_work_mem


class WorkMemoryProfileTests(unittest.TestCase):
    def plan(self, tuned):
        plan = {"protocol": "ogc", "corpus_key": "v2", "servers": suite.SERVERS}
        if tuned:
            plan["v2_ogc_work_mem_mib"] = 16
        plan["effective_compose"] = {s: {"services": {f"postgis-{s}": {
            "command": ["postgres", "-c", "work_mem=16MB"] if tuned else ["postgres"]
        }}} for s in suite.SERVERS}
        return plan

    def test_require_exact_database_setting_and_symmetric_commands(self):
        for tuned, expected in ((True, "16384"), (False, "4096")):
            plan = self.plan(tuned)
            validate_ogc_work_mem(plan, {"settings": {"work_mem": expected}})
            with self.assertRaisesRegex(ValueError, "work_mem"):
                validate_ogc_work_mem({k: v for k, v in plan.items() if k != "effective_compose"}, {})
            for database in ({}, {"settings": {}}, {"settings": None}, {"settings": {"work_mem": int(expected)}}):
                with self.subTest(database=database), self.assertRaisesRegex(ValueError, "work_mem"):
                    validate_ogc_work_mem(plan, database)
            service = plan["effective_compose"]["geoserver"]["services"]["postgis-geoserver"]
            for command in (None, {}, [], ["postgres", 42], ["postgres", "-c", "work_mem=32MB"],
                            ["postgres", "-cwork_mem=16MB"],
                            ["postgres", "-c", "work_mem=4MB", "-c", "work_mem=16MB"]):
                service["command"] = command
                with self.subTest(command=command), self.assertRaisesRegex(ValueError, "work_mem"):
                    validate_ogc_work_mem(plan)
        plan = self.plan(True)
        for servers in (None, "honua", ["honua", "honua", "geoserver"]):
            with self.subTest(servers=servers), self.assertRaisesRegex(ValueError, "work_mem"):
                validate_ogc_work_mem({**plan, "servers": servers})
        del plan["effective_compose"]["honua"]
        with self.assertRaisesRegex(ValueError, "work_mem"):
            validate_ogc_work_mem(plan)

    def test_index_and_campaign_must_agree_before_replay(self):
        for tuned in (True, False):
            job = full_suite_plan.feature_job("ogc", "v2")
            if not tuned:
                job["v2_ogc_work_mem_mib"] = 16
            with patch.object(suite, "feature_plan", return_value=self.plan(tuned)), \
                    self.assertRaisesRegex(ValueError, "work_mem differs"):
                suite.feature(Path("campaign"), {job["id"]: job})

    def test_tuned_profile_is_visible_on_withheld_rows_and_only_in_complex_ogc(self):
        jobs = [full_suite_plan.feature_job("ogc", corpus) for corpus in ("v1", "v2")]
        cells = [f"{j['id']}/{s}" for j in jobs for s in j["scenarios"]]
        coverage = {"accounted": True, "complete": False, "planned": len(cells), "covered": 0,
                    "unsupported_cells": [], "invalid_cells": cells, "issues": [], "unaccounted": [],
                    "invalid_measurements": {c: ["failed measurement"] for c in cells}, "v2_ogc_work_mem_mib": 16}
        with patch.object(suite, "verify", return_value=coverage), patch.object(suite, "load"), \
                patch.object(suite, "inventory", return_value={"jobs": jobs}), patch.object(report, "measurements"):
            result = report.build(Path("index.json"))
        self.assertEqual(result["v2_ogc_work_mem_mib"], 16)
        tagged = [name for name, row in result["cells"].items() if row.get("v2_ogc_work_mem_mib") == 16]
        self.assertEqual(tagged, [name for name in cells if name.startswith("feature-ogc-v2/")])
        self.assertEqual(len(tagged), 15)
        self.assertEqual("\n".join(report.table_lines(result["cells"])).count("`work_mem` of 16 MiB"), 1)
