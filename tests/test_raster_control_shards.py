"""Supplemental controls must cover every measured product once at each load."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite as suite
import full_suite_plan


class RasterControlShardsTest(unittest.TestCase):
    def setUp(self):
        self.jobs = {job["id"]: job for job in (full_suite_plan.raster_job(), full_suite_plan.wms_job("fixed"), full_suite_plan.wms_job("moving"))}
        self.gaps = {f"raster/wcs/large/vu{vu}" for vu in (1, 4, 16)}
        self.measured = {f"{name}/{s}" for name, job in self.jobs.items() for s in job["scenarios"]} - self.gaps
        products = {s.rsplit("/", 1)[0] for s in self.jobs["raster"]["scenarios"]} - {"wcs/large"}
        first = {"wcs/small", "cog-export/small"}
        self.products = {"first": first, "second": products - first, "images": set(suite.PLAN["wms_replay"]["products"])}
        self.groups = [dict(job=job, vus=vu, four=f"{job}-{vu}-{part}-4", eight=f"{job}-{vu}-{part}-8", result=part)
                       for job in self.jobs for vu in (1, 4)
                       for part in (("first", "second") if job == "raster" else ("images",))]
        self.measurements = suite.raster_identity.Measurements()
        self.failed = {}
        self.rejected = {}

    def verify(self):
        def replay(root, group, wms, *, control_vu, measurements):
            self.assertIs(measurements, self.measurements)
            self.assertEqual(control_vu, group["vus"])
            self.assertEqual(wms, group["job"] != "raster")
            return group["job"], self.products[group["result"]], self.rejected.get(group["four"], [])

        with patch.object(suite, "raster_calibration", side_effect=replay):
            return suite.supplemental_controls(Path("."), self.groups, self.jobs, self.measured, self.gaps,
                                               self.failed, measurements=self.measurements)

    def test_disjoint_groups_preserve_failures_and_exclusions_at_each_load(self):
        failure = {"scenario": "wcs/small", "server": "geoserver", "vus": 1, "eligible": False}
        self.rejected[self.groups[0]["four"]] = [failure]
        self.failed["raster/cog-export/medium/vu4"] = ["wrong TIFF"]
        self.groups.reverse()
        result = self.verify()
        expected = {cell for cell in self.measured if not cell.endswith("/vu16")}
        self.assertEqual(len(expected), 40)
        withheld = {"raster/wcs/small/vu1", "raster/cog-export/medium/vu4"}
        self.assertEqual(result["supplemental_qualified_cells"], sorted(expected - withheld))
        self.assertEqual(result["supplemental_withheld_cells"], sorted(withheld))
        self.assertEqual(result["invalid_supplemental_calibrations"], [dict(job="raster", **failure)])

    def test_overlap_is_invalid_even_when_union_is_complete(self):
        self.products["second"].add("wcs/small")
        with self.assertRaisesRegex(ValueError, "duplicated supplemental"):
            self.verify()

    def test_entire_group_cannot_repeat_or_go_missing_at_one_load(self):
        group = self.groups.pop(0)
        with self.assertRaisesRegex(ValueError, "incomplete supplemental"):
            self.verify()
        self.groups.extend([group, group])
        with self.assertRaisesRegex(ValueError, "duplicated supplemental"):
            self.verify()

    def test_empty_excluded_or_unmeasured_products_are_invalid(self):
        for invalid in (set(), {"wcs/large"}, {"wcs/unknown"}):
            with self.subTest(products=invalid), self.assertRaisesRegex(ValueError, "mismatches measured"):
                self.products["first"] = invalid
                self.verify()
        self.products["first"] = {"wcs/small", "cog-export/small"}
        self.measured.remove("raster/cog-export/small/vu4")
        with self.assertRaisesRegex(ValueError, "mismatches measured"):
            self.verify()

    def test_wms_still_requires_one_complete_control_per_mode_and_load(self):
        fixed = next(group for group in self.groups if group["job"] == "wms-fixed")
        self.products["one"] = {"native256"}
        self.products["rest"] = self.products["images"] - self.products["one"]
        fixed["result"] = "one"
        self.groups.append(dict(fixed, result="rest"))
        with self.assertRaisesRegex(ValueError, "mismatches measured"):
            self.verify()
