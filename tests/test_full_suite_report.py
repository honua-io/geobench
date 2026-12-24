"""Full-suite review tables must preserve pairings and every planned cell."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite_report as report


class ReviewTables(unittest.TestCase):
    def test_repeated_controls_report_initial_failure_and_withheld_reason(self):
        trial = {"passed": False, "step": "isolated-honua", "servers": {
            "honua": {"deltas_pct": {"observer_off_vs_isolated": {"throughput": -2, "p95": 5.49},
                                      "observer_on_vs_off": {"throughput": 1, "p95": 4}}}}}
        controls = {"original": trial, "repeat": trial, "pooled_sensitivity": {}}
        coverage = {"feature_control": controls}
        self.assertIn("Timing did not start", report.reason("feature-ogc-v2/empty", coverage))
        self.assertEqual(report.reason("feature-ogc/empty", coverage), "")
        table = "\n".join(report.control_lines(controls))
        self.assertIn("Initial | Honua | 2.000% | 5.490%", table)
        self.assertIn("Pooled | GeoServer | — | —", table)
        self.assertIn("withheld", table)
        self.assertIn("All three GeoServer rows cover only the monitoring overhead check", table)
        controls["repeat"] = {"passed": True, "servers": {}}
        table = "\n".join(report.control_lines(controls))
        self.assertIn("Only the repeat supplied timings", table)
        self.assertIn("The initial calibration stopped", table)
        self.assertNotIn("All three GeoServer rows", table)

    def test_small_positive_ratio_is_visible_for_tile_delivery(self):
        self.assertEqual(report.format_ratio(1 / 3200), "0.000313")
        self.assertEqual(report.format_ratio(0.5), "0.500")
        self.assertEqual(report.format_ratio(1), "1.000")

    def test_matching_requests_and_failed_load_controls_are_marked_for_review(self):
        one, other = "raster/wcs/small/vu1", "raster/cog-export/small/vu1"
        different = "raster/wcs/small/vu16"
        image = "wms-fixed/native256/vu4"
        pair = {"honua": {"rps": 10, "p95": 1}, "geoserver": {"rps": 5, "p95": 2}}
        metrics = report.summarize({1: pair}, 1)
        good = {"clients": 1, "pairs": 1, "status": "compared", "cache_tier": "baseline", **metrics}
        bad = {"clients": 1, "status": "withheld", "cache_tier": "baseline", "reason": "wrong pixels"}
        primary = {one: dict(good), other: bad, different: dict(good, clients=16), image: dict(good, clients=4)}
        extra = {one: dict(good), other: bad, image: dict(bad, clients=4)}
        report.flag_conflicts(primary, extra, [[one, other]])
        self.assertEqual(primary[one]["status"], "compared")
        self.assertIn(other, primary[one]["cautions"][0])
        self.assertIn(other, extra[one]["cautions"][0])
        self.assertNotIn("cautions", primary[different])
        self.assertIn("this client count", primary[image]["cautions"][0])
        rendered = report.markdown({"planned": 4, "compared": 3, "cells": primary, "supplemental": extra,
                                    "shared_raster_requests": [[one, other]]})
        self.assertIn("2 primary comparisons have conflicting evidence", rendered)
        self.assertEqual(rendered.count("**Diagnostic only**"), 3)
        self.assertIn("identical requests", rendered)

    def test_mark_native_lookups_mixes_and_cached_delivery_only(self):
        cells = {f"{job['id']}/{scenario}": {"status": "compared"} for job in report.suite.inventory()["jobs"]
                 for scenario in job["scenarios"]}
        cells["feature-wms/mixed:vus:50"] = {"status": "withheld"}
        report.flag_endpoint_differences(cells, {})
        marked = {name for name, row in cells.items() if "diagnostic_reason" in row}
        self.assertEqual(len(marked), 19)
        for size in ("small", "medium", "large"):
            self.assertIn(f"benchmark-geoservices-identify/{size}", marked)
            self.assertNotIn(f"benchmark-geoservices-query/{size}", marked)
        self.assertIn("benchmark-mvt-tiles/z4", marked)
        self.assertIn("benchmark-mvt-tiles/z14", marked)
        self.assertIn("feature-wms/mixed:vus:1", marked)
        self.assertIn("feature-wms/wms-getfeatureinfo-medium", marked)
        self.assertIn("benchmark-wms-getfeatureinfo/small", marked)
        self.assertIn("benchmark-wmts/z0", marked)
        self.assertNotIn("feature-wms/mixed:vus:50", marked)
        self.assertNotIn("feature-wms/wms-reprojection-small", marked)
        self.assertNotIn("feature-ogc/mixed:vus:1", marked)

    def test_tile_rows_use_recorded_tiers_and_keep_other_differences(self):
        def reasons(tiers):
            cells = {name: {"status": "compared"} for name in ("benchmark-wmts/z0", "benchmark-mvt-tiles/z4")}
            report.flag_endpoint_differences(cells, tiers)
            return [row.get("diagnostic_reason") for row in cells.values()]

        planned = report.suite.PLAN["benchmark"]["native_tile_delivery"]
        contents = "Vector tiles can differ in edge features and compression"
        unknown = "WMTS includes each server’s native caching behavior. The cache tiers are unknown"
        self.assertEqual(reasons(planned), [unknown, contents])
        confirmed = dict.fromkeys(planned, {"honua": "render_per_request", "geoserver": "warm_tile_cache"})
        self.assertEqual(reasons(confirmed), ["cache tier mismatch: warmed tile cache vs render per request"] * 2)
        for tier in ("warm_tile_cache", "render_per_request"):
            matched = {track: dict.fromkeys(report.suite.SERVERS, tier) for track in planned}
            self.assertEqual(reasons(matched), [None, contents])
        # An archive without a declaration never inherits the tiers of today's plan.
        self.assertEqual(reasons({}), [unknown, contents])

    def test_shared_check_failures_name_the_failed_request(self):
        coverage = {"invalid_feature": [{"job": "feature-gsr-v2", "scenarios": ["empty"],
                                         "failures": {"honua": [{"id": "parcel-equality", "failure": "HTTP 500"}]},
                                         "passed_requests": {"honua": ["empty"]}}]}
        self.assertEqual(report.reason("feature-gsr-v2/empty", coverage),
                         "Honua passed this request but failed the shared feature checks (parcel-equality: HTTP 500)")

    def test_an_over_budget_row_names_the_server_and_keeps_the_other_measurement(self):
        counts = {"honua": report.suite.k6_results.error_counts(5, 1000), "geoserver": report.suite.k6_results.error_counts(0, 1000)}
        measured = {"throughput": {"median": 50}, "p95": {"median": 7}}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "run").mkdir()
            for name, data in (
                ("campaign.json", {"protocol": "gsr", "corpus_key": "v1"}),
                ("report.json", {"invalid_rows": [{"scenario": "equality", "servers": ["geoserver", "honua"],
                                                   "responsible": ["honua"], "explicit_errors": counts}],
                                 "scenarios": {"equality": {"honua": {"status": "failed"},
                                                            "geoserver": {"summary_of_repetitions": measured}}}})):
                (Path(tmp) / "run" / name).write_text(json.dumps(data))
            rows = report.over_budget_rows({"feature": ["run"]}, Path(tmp))
        self.assertEqual({"geoserver": {"rps": 50, "p95": 7}}, rows["feature-gsr/equality"]["measured"])
        cell = {"clients": 10, "status": "withheld", "cache_tier": "baseline", "reason": "honua failed", **rows["feature-gsr/equality"]}
        text = report.markdown({"planned": 1, "compared": 0, "cells": {"feature-gsr/equality": cell}})
        self.assertIn("Invalid rows by responsible server: honua 1.", text)
        self.assertIn("| equality | 10 | — | failed | 50.00 | failed | 7.00 | withheld (honua failed) |", text)

    def test_errors_are_disclosed_and_only_a_lead_within_their_bound_is_diagnostic(self):
        def row(errors, rps, bounded):
            metrics = {"rps": rps, "p50": 1, "p95": 2, "p99": 3,
                       "explicit_errors": report.suite.k6_results.error_counts(errors, 10_000)}
            return report.feature_shape({**metrics, "error_bound": {**metrics, "rps": bounded}} if errors else metrics)

        pair = {"honua": {"rps": 100, "p95": 2}, "geoserver": {"rps": 95, "p95": 2}}
        for bounded, diagnostic in ((99, False), (90, True)):
            disclosed = report.error_disclosure({"honua": [row(5, 100, bounded)], "geoserver": [row(0, 95, 95)]})
            self.assertEqual(["throughput"] if diagnostic else [], disclosed["leads_within_error_bound"])
            cell = {"clients": 10, "pairs": 1, "status": "compared", "cache_tier": "baseline", **report.summarize({1: pair}, 1), **disclosed}
            text = "\n".join(report.table_lines({"feature-gsr/equality": cell}))
            self.assertIn("honua 5 of 10,000 (0.05%)", text)
            self.assertEqual(diagnostic, "Diagnostic only" in text)

    def test_long_exclusions_are_listed_once_below_each_table(self):
        note = "Response check failed. " * 9
        row = {"status": "withheld", "clients": 10, "reason": note, "cache_tier": "baseline"}
        rows = {f"{job}/{scenario}": row for job in ("feature-gsr", "feature-gsr-v2")
                for scenario in ("a", "b")}
        text = "\n".join(report.table_lines(rows))
        self.assertEqual(text.count("withheld (see note 1)"), 4)
        self.assertEqual(text.count("1. " + note.strip()), 2)
        self.assertNotIn("note 2", text)
        self.assertEqual(rows["feature-gsr/a"]["reason"], note)

    def test_incomplete_index_stops_before_reading_results(self):
        with patch.object(report.suite, "verify", return_value={
                "accounted": False, "issues": [], "unaccounted": ["feature-ogc/empty"]}):
            with self.assertRaisesRegex(ValueError, "feature-ogc/empty"):
                report.build(Path("index.json"))

    def test_incomplete_index_creates_no_review_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "evidence"
            with patch.object(report.suite, "verify", return_value={
                    "accounted": False, "issues": ["missing archive"], "unaccounted": []}):
                with self.assertRaisesRegex(ValueError, "missing archive"):
                    report.main(["index.json", "--review-dir", str(dest)])
            self.assertFalse(dest.exists())

    def test_paired_ratio_is_not_division_of_medians(self):
        pairs = {rep: {"honua": {"rps": h, "p95": 5}, "geoserver": {"rps": g, "p95": 3}}
                 for rep, (h, g) in enumerate([(10, 1), (1, 10), (11, 11)], 1)}
        row = report.summarize(pairs, 3)
        self.assertEqual(row["honua_over_geoserver"]["rps"], {"min": 0.1, "median": 1, "max": 10})
        # Change one arm without changing the paired median.
        pairs[1]["honua"]["rps"] = 20
        row = report.summarize(pairs, 3)
        self.assertEqual(row["honua_over_geoserver"]["rps"]["median"], 1)
        self.assertEqual(row["honua"]["rps"]["median"], 11)
        self.assertEqual(row["geoserver"]["rps"]["median"], 10)
        with self.assertRaisesRegex(ValueError, "missing or extra"):
            report.summarize(pairs, 4)
        pairs[2].pop("honua")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            report.summarize(pairs, 3)

    def test_calibration_cause_is_distinct_from_paired_exclusion(self):
        failure = "GeoServer returned two invalid images on the 4-CPU generator"
        evidence = [{"job": "wms-fixed", "scenario": "zoom256", "vus": 16, "server": arm,
                     "rps_delta_pct": None, "p95_delta_pct": None, "details": [failure]}
                    for arm in ("honua", "geoserver")]
        coverage = {"invalid_calibrations": evidence}
        self.assertEqual(report.reason("wms-fixed/zoom256/vu1", coverage),
                         f"Generator trial at 16 clients failed ({failure})")
        self.assertEqual(report.reason("wms-moving/zoom256/vu1", coverage), "")
        self.assertEqual(report.reason("wms-fixed/zoom256/vu1", coverage, supplemental=True), "")

    def test_feature_reasons_distinguish_direct_pass_fail_and_shared_checks(self):
        coverage = {"invalid_feature": [{
            "job": "feature-gsr", "scenarios": ["page-medium", "bbox-small", "empty", "mixed:vus:10"],
            "passed_requests": {"geoserver": ["empty"]},
            "failures": {"geoserver": [
                {"id": "page-medium", "failure": "wrong feature count", "expected": 100, "returned": 100000},
                {"id": "bbox-small", "failure": "wrong ID sequence", "expected": 35, "returned": 35}]}}]}
        self.assertIn("100,000 features. The expected count was 100",
                      report.reason("feature-gsr/page-medium", coverage))
        self.assertEqual(report.reason("feature-gsr/bbox-small", coverage),
                         "GeoServer failed this request (wrong ID sequence)")
        self.assertIn("passed this request", report.reason("feature-gsr/empty", coverage))
        mix = report.reason("feature-gsr/mixed:vus:10", coverage)
        self.assertIn("failed the shared feature checks", mix)
        self.assertNotIn("this request", mix)

    def test_report_includes_both_servers_failed_preflight_checks(self):
        coverage = {"fatal_feature": [{"job": "feature-gsr-v2", "scenarios": ["parcel-equality", "buffer-distance"],
                                      "honua_failures": [{"id": "buffer-distance", "failure": "wrong feature count"}],
                                      "failures": [{"failure": "java.lang.OutOfMemoryError: Java heap space"}] * 2}]}
        for scenario in ("parcel-equality", "buffer-distance"):
            reason = report.reason("feature-gsr-v2/" + scenario, coverage)
            self.assertIn("Honua failed buffer-distance (wrong feature count)", reason)
            self.assertIn("GeoServer ran out of Java heap memory in two separate preflights", reason)
        self.assertEqual(report.reason("feature-ogc-v2/buffer-distance", coverage), "")
        coverage["fatal_feature"][0]["failures"] = [{"expected": 100, "returned": 101,
                                                     "request": "parcel-equality"}] * 2
        coverage["fatal_feature"][0]["honua_failures"] = []
        reason = report.reason("feature-gsr-v2/parcel-equality", coverage)
        self.assertEqual(reason, "GeoServer received a request for 100 parcels and returned 101 in both preflights")
        self.assertIn("preflight stopped at parcel-equality",
                      report.reason("feature-gsr-v2/buffer-distance", coverage))
        failure = {"server": "honua", "detail": "The SQL trace did not verify the planner profile"}
        coverage["fatal_feature"][0]["additional_failures"] = [failure] * 2
        note = report.reason("feature-gsr-v2/parcel-equality", coverage)
        self.assertEqual(note.count("Honua passed the response checks. The SQL trace"), 1)

    def test_failed_window_excludes_its_scenario_from_all_pairs(self):
        job = "feature-ogc-v2"
        bad, good = "mixed:vus:50", "mixed:vus:100"
        eligible = {f"{job}/{good}"}
        failure = "pair1-geoserver measurement: 2 invalid responses"
        coverage = {"invalid_measurements": {f"{job}/{bad}": [failure]}}
        self.assertEqual(report.reason(f"{job}/{bad}", coverage), failure)
        self.assertEqual(report.reason(f"{job}/{good}", coverage), "")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = {"benchmark": [], "feature": ["."], "wms_replay": [], "raster": []}
            (root / "campaign.json").write_text(json.dumps({"protocol": "ogc", "corpus_key": "v2"}))
            attempts = []
            for rep in range(1, 6):
                for server in report.suite.order(rep):
                    row = {"throughput": rep, "latency_ms": {"p95": 6}}
                    failed = rep == 1 and server == "geoserver"
                    attempts.append({"server": server, "repetition": rep,
                                     "rows": {bad: {} if failed else row, good: row}})
            (root / "report.json").write_text(json.dumps({"attempts": attempts}))
            rows = report.measurements(index, root, eligible)
            self.assertEqual(set(rows), eligible)
            self.assertEqual(rows[f"{job}/{good}"]["pairs"], 5)
            self.assertEqual(rows[f"{job}/{good}"]["geoserver"]["rps"]["median"], 3)

    def test_combines_distinct_formats_and_preserves_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = {"benchmark": [], "feature": ["."], "wms_replay": ["."], "raster": ["raster.json"]}
            attempts, blocks = [], []

            def save(name, data):
                (root / name).write_text(json.dumps(data))

            for rep in range(1, 7):
                servers = report.suite.order(rep)
                for arm in servers:
                    blocks.append({"product": "zoom256", "clients": 4, "arm": arm,
                                   "repeat": rep, "passed_s": rep, "p95_ms": 12})
                if rep == 6:
                    continue
                for arm in servers:
                    attempts.append({"server": arm, "repetition": rep, "rows": {
                        "mixed:vus:50": {"throughput": rep, "latency_ms": {"p95": 6}}}})
                directory = str(rep)
                index["benchmark"].append(directory)
                (root / directory).mkdir()
                save(f"{directory}/report.json", {"results": {arm: {"concurrent": {
                    "1": {"rps": rep, "p95": 1}, "workload:1:like": {"rps": 90, "p95": 4}}}
                    for arm in servers}})
                for arm in servers:
                    # Two values that round to the same one-decimal report number.
                    save(f"{directory}/{arm}-concurrent-run1.json", {"metrics": {
                        "http_reqs{concurrency:1}": {"count": rep * 120 + int(arm == "honua")},
                        "http_req_duration{concurrency:1}": {"p(95)": 1.012 if arm == "honua" else 1.035}}})
            save("index.json", index)
            save("report.json", {"attempts": attempts})
            save("campaign.json", {"protocol": "ogc", "corpus_key": "v1"})
            save("summary.json", {"moving": True})
            save("blocks.json", blocks)
            save("raster.json", {})
            pairs = [{"results_dir": str(rep)} for rep in range(1, 6)]
            for pair in pairs:
                (root / pair["results_dir"]).mkdir(exist_ok=True)
                for arm in servers:
                    save(f"{pair['results_dir']}/{arm}-wcs-run1.json", {"metrics": {
                        "http_reqs{bbox_size:small}": {"count": 60},
                        "http_req_duration{bbox_size:small}": {"p(95)": 3.012 if arm == "honua" else 3.035}}})
            metrics = {"rps": report.distribution([2]), "p95": report.distribution([3])}
            result = {"arms": dict.fromkeys(report.suite.SERVERS, metrics), "eligible_pairs": 5,
                      "honua_over_geoserver": {"rps": report.distribution([1])}}
            groups = [{"vus": 16, "pairs": pairs, "scenarios": {"wcs/small": result}}]
            all_cells = {f"{j['id']}/{s}" for j in report.suite.inventory()["jobs"] for s in j["scenarios"]}
            compared = {"benchmark-concurrent/1", "feature-ogc/mixed:vus:50",
                        "wms-moving/zoom256/vu4", "raster/wcs/small/vu16"}
            invalid = {"feature-gsr/page-deep"}
            coverage = {"accounted": True, "complete": False, "planned": len(all_cells), "covered": 4,
                        "unaccounted": [], "issues": [], "invalid_cells": list(invalid),
                        "unsupported_cells": list(all_cells - compared - invalid)}
            coverage["invalid_feature"] = [{"job": "feature-gsr", "scenarios": ["page-deep"],
                                            "failures": {"geoserver": [{"failure": "count"}]}}]
            coverage["unsupported"] = [{"job": job["id"], "scenarios": list(job["scenarios"]),
                                        "server": "geoserver", "reason": "missing"} for job in report.suite.inventory()["jobs"]]
            next(j for j in coverage["unsupported"] if j["job"] == "feature-gsr")["scenarios"].remove("page-deep")
            with patch.object(report.suite, "verify", return_value=coverage), patch.object(
                    report.runpy, "run_path", return_value={"summarize": lambda *_: {"groups": groups}}):
                dest = root / "evidence"
                report.main([str(root / "index.json"), "--replay-workers", "2", "--review-dir", str(dest)])
                report.suite.verify.assert_called_once_with(root / "index.json", replay_workers=2)
            self.assertEqual(dest.stat().st_mode & 0o077, 0)
            self.assertEqual(json.loads((dest / "review.json").read_text()), coverage)
            output = json.loads((dest / "report.json").read_text())
            self.assertEqual((dest / "report.md").read_text(), report.markdown(output))
            rows = output["cells"]
            self.assertEqual(set(rows), all_cells)
            self.assertEqual(rows["feature-gsr/page-deep"], {"clients": 10, "cache_tier": "baseline",
                "status": "withheld",
                "reason": "GeoServer failed the shared feature checks (count)"})
            self.assertEqual(rows["wms-moving/zoom256/vu4"]["honua"]["rps"]["median"], 3.5)
            self.assertEqual(rows["feature-ogc/mixed:vus:50"]["clients"], 50)
            self.assertEqual(rows["raster/wcs/small/vu16"]["pairs"], 5)
            self.assertAlmostEqual(rows["raster/wcs/small/vu16"]["honua_over_geoserver"]["p95"]["median"],
                                   3.012 / 3.035)
            self.assertEqual(report.suite.benchmark_metrics(root / "1", "wcs", "small", "honua")["rps"], 2)
            text = report.markdown(output)
            self.assertIn("| mixed | 1 | 5 | 3.01 | 3.00 |", text)
            ratios = rows["benchmark-concurrent/1"]["honua_over_geoserver"]
            self.assertAlmostEqual(ratios["rps"]["median"], 361 / 360)
            self.assertAlmostEqual(ratios["p95"]["median"], 1.012 / 1.035)
            self.assertIn("| zoom256 | 4 | 6 |", text)
            self.assertIn("| page-deep | 10 | — | — | — | — | — | withheld "
                          "(GeoServer failed the shared feature checks (count)) |", text)
            self.assertTrue(output["accounted"])
            self.assertFalse(output["complete"])
            self.assertEqual(rows["benchmark-wmts/z0"]["cache_tier"], "native_tile_delivery")
            self.assertEqual(rows["benchmark-mvt-tiles/z4"]["cache_tier"], "native_tile_delivery")
            self.assertEqual(rows["benchmark-concurrent/1"]["cache_tier"], "baseline")
            self.assertEqual(text.count("*Native tile delivery*"), 2)
            self.assertIn("*Baseline with warm service state*", text)
            self.assertIn("This measures tile delivery", text)
            self.assertEqual(output["compared"], 4)

            # The same timings can pass different controls at different loads.
            name = "wms-moving/zoom256/vu4"
            coverage["invalid_cells"].append(name)
            coverage["covered"] = 3
            coverage["invalid_calibrations"] = [{"job": "wms-moving", "scenario": "zoom256", "vus": 16}]
            coverage["supplemental_qualified_cells"] = [name]
            coverage["supplemental_withheld_cells"] = ["wms-moving/zoom256/vu1"]
            coverage["unsupported_cells"].remove("wms-moving/zoom256/vu1")
            coverage["invalid_cells"].append("wms-moving/zoom256/vu1")
            gap = next(j for j in coverage["unsupported"] if j["job"] == "wms-moving")
            gap["scenarios"].remove("zoom256/vu1")
            gap["scenarios"].remove("zoom256/vu4")
            coverage["invalid_supplemental_calibrations"] = [
                {"job": "wms-moving", "scenario": "zoom256", "vus": 1, "server": "honua",
                 "rps_delta_pct": 6.3, "p95_delta_pct": -2}]
            with patch.object(report.suite, "verify", return_value=coverage), patch.object(
                    report.runpy, "run_path", return_value={"summarize": lambda *_: {"groups": groups}}):
                output = report.build(root / "index.json")
            self.assertEqual(output["compared"], 3)
            self.assertNotIn("honua", output["cells"][name])
            self.assertIn("16 clients", output["cells"][name]["reason"])
            self.assertEqual(output["supplemental"][name]["honua"]["rps"]["median"], 3.5)
            text = report.markdown(output).split("## Additional checks at one and four clients")[1]
            self.assertIn("1 of 2", text)
            self.assertIn("at 1 client (+6.30%", text)
            self.assertNotIn("16 clients", text)
