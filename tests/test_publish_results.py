import contextlib
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE, error_counts
from feature_error_budget import summary_of_repetitions
from feature_markdown import render_feature_report
from feature_scores import bounded_throughput
from k6_results import record_exit_status
from table_total_probe import redact_probe_log
from test_error_budget import summary
from test_table_total_reuse import (
    EXACT,
    METADATA,
    RunEvidence,
    executed,
    line,
    probe_log,
)

SPEC = importlib.util.spec_from_file_location("publish_results", ROOT / "scripts/publish-results.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)


EVIDENCE = {"benchmark-metadata.json", "report.json", "campaign.json"}
SCENARIOS = {test: definition["scenarios"] for test, definition in publisher.REPORT["TEST_DEFINITIONS"].items()}


def scheduled(value):
    """Add the error budget, and the number of runs and the duration if the value lists tracks."""
    value = {BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE, **value}
    if "tests" not in value:
        return value
    return {"runs": 1, **value, "tests": {test: {"scenario_duration_seconds": 100, **entry} for test, entry in value["tests"].items()}}


def scored_under_budget(name, value):
    """State the current error budget, so that each test reaches the check it names."""
    value = scheduled(value)
    if name == "campaign.json":
        return {"servers": ["honua", "geoserver"], "scenarios": ["equality"], "repetitions": 1, "measurement": 100,
                "mode": "comparison", "profile": "source", **value}
    if name == "report.json" and "run_metadata" in value:
        value["run_metadata"] = scheduled(value["run_metadata"])
        return with_scored_rows(value)
    if name == "report.json":
        row = {"requests": {"equality": 9994}, "counts": {"measurement": 10_000}, "errors_before_drain": 6, "failures": [],
               "wrong_answers": 0, "explicit_errors": error_counts(6, 10_000), "throughput": 99.94, "latency_sum_ms": 9994,
               "longest_ms": 4, "latency_ms": {"p50": 1, "p95": 2, "p99": 3}}
        row["error_bound"] = {**row["latency_ms"], "throughput": bounded_throughput(row, 100)}
        ratios = {f"honua_over_geoserver_{name}": 1.0 for name in ("throughput", "p50", "p95", "p99")}
        servers = ("honua", "geoserver")
        return {"scenarios": {"equality": {server: {
            **row, "repetitions": [{"repetition": 1, **row}], "summary_of_repetitions": summary_of_repetitions([row])} for server in servers}}, "invalid_rows": [],
                "valid": True, "publishable": True, "publication_failures": [], "dataset": "100K points only",
                "server_database_budget": {}, "generator_budget": {},
                "paired_ratios": [{"scenario": "equality", "repetition": 1, **ratios}],
                "attempts": [{"server": server, "repetition": 1, "rows": {"equality": row}} for server in servers], **value}
    return value


def with_scored_rows(report):
    """Score one clean row of every track on each server that the report has results for."""
    metadata = report["run_metadata"]
    runs, tests = [f"run{number + 1}" for number in range(metadata.get("runs", 1))], metadata.get("tests", {})
    counts = error_counts(0, 1000 * len(runs))
    score = {"rps": 10.0, "p50": 1.0, "p95": 2.0, "p99": 3.0, "scored_requests": 1000, "measured_seconds": 100, "mean_ms": 1.0, "longest_ms": 4.0}
    row = {"explicit_errors": counts, "explicit_errors_by_run": {run: error_counts(0, 1000) for run in runs}, "error_rate_pct": 0.0,
           "score_by_run": dict.fromkeys(runs, score), **{name: score[name] for name in ("rps", "p50", "p95", "p99")}}
    rows = {test: {name: row for name in entry.get("selected_scenarios", [definition["id"] for definition in SCENARIOS[test]])} for test, entry in tests.items()}
    return {"failed_cells": [], "invalid_rows": [], "unsupported_cells": [], "runs": len(runs),
            "k6_exit_status": {f"{server}-{test}-{run}.json": 0 for server in report["results"] for test in tests for run in runs},
            "timestamp": "2026-10-07T00:00:00+00:00", "invalid_runs": {}, "raster_delivery": [], "response_shape_audits": {},
            "superseded_runs": [], "overall_results": {server: {} for server in report["results"]},
            **report, "results": {server: {**rows, **given} for server, given in report["results"].items()}}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.run_id = "20261007-control"
        self.raw = self.root / "results" / self.run_id
        self.raw.mkdir(parents=True)
        self.names = [
            "report.md", "report.json", "benchmark-metadata.json",
            "fairness-audit.txt", "system-cards/honua.json", "k6-summaries.json",
        ]
        metadata = {"servers": ["honua"], "runs": 5, "tests": {"wmts": {}}}
        self.write("report.json", {"results": {"honua": {}}, "run_metadata": metadata})
        self.write("benchmark-metadata.json", metadata)
        self.write("fairness-audit.txt", "PASS: no fairness gotchas detected\n")
        self.write("system-cards/honua.json", {"server": "honua", "image": "example:1.0"})
        self.approval = self.root / "review.json"
        self.approve()

    def write(self, name, value):
        if name in EVIDENCE and isinstance(value, dict):
            value = scored_under_budget(name, value)
        path = self.raw / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value) if isinstance(value, (dict, list)) else value)
        if name == "report.json" and isinstance(value, dict) and "run_metadata" in value:
            self.write_summaries(value)
        if name in ("report.json", "campaign.json"):
            self.render()
        return path

    def render(self):
        """Render report.md from the records on disk, as the harness does. A malformed report keeps the previous one."""
        report, campaign = (json.loads(path.read_text()) if (path := self.raw / name).exists() else None
                            for name in ("report.json", "campaign.json"))
        with contextlib.suppress(KeyError):
            (self.raw / "report.md").write_text(render_feature_report(campaign, report) if campaign and "scenarios" in report
                                                else publisher.REPORT["render_report"](report))

    def write_summaries(self, report):
        """Write the raw k6 summaries behind the clean rows of the report, and package them."""
        for name in report["k6_exit_status"]:
            server, test, _ = publisher.REPORT["parse_result_filename"](name)
            definitions = [row for row in SCENARIOS[test] if row["id"] in report["results"][server][test]]
            raw = summary(requests=1000, scenarios=[row["tag_value"] for row in definitions], tag_key=definitions[0]["tag_key"])
            (self.raw / name).write_text(json.dumps(raw))
            record_exit_status(self.raw / name, 0)
        packaged = publisher.archive(self.raw, report["k6_exit_status"])
        (self.raw / "k6-summaries.json").write_text(json.dumps(packaged))

    def approve(self, names=None):
        review = publisher.review_plan(self.root, self.run_id, names or self.names)
        review.update({
            "decision": "approved", "approved_by": "Fixture reviewer",
            "approved_at": "2000-01-01T00:00:00Z",
            "reference": "https://example.invalid/reviews/42",
            "harness_revision": "a" * 40,
            "raw_evidence_reference": "https://example.invalid/evidence/control.zip",
        })
        self.approval.write_text(json.dumps(review))
        return review

    def promote(self, **kwargs):
        return publisher.promote(self.root, self.run_id, self.approval, **kwargs)

    def test_plan_is_pending_and_dry_run_copies_nothing(self):
        plan = publisher.review_plan(self.root, self.run_id, self.names)
        self.assertEqual(plan["decision"], "pending")
        self.assertIsNone(plan["approved_by"])
        self.assertEqual(self.promote()["mode"], "dry-run")
        self.assertFalse((self.root / "published").exists())

    def add_probe(self, log=None, **receipt):
        run = RunEvidence()
        run.root = self.raw
        metadata = scheduled({**METADATA, "servers": ["honua"], "runs": 5})
        run.write(metadata=metadata, log=redact_probe_log(probe_log(["pagination/shallow", "pagination/deep"])) if log is None else log, **receipt)
        self.write("report.json", self.probe_report(metadata))
        return [*self.names, "honua-table-total-probe.log", "honua-table-total-probe.json", "honua-runtime.json"]

    def probe_report(self, metadata, **found):
        verified = {"tier": "baseline", "reason": None, "count_policies": EXACT, **found}
        return {"valid": True, "results": {name: {} for name in metadata["servers"]}, "run_metadata": {**metadata, "verified_table_total_reuse": verified}}

    def test_every_row_must_follow_from_the_packaged_k6_summaries(self):
        report = json.loads((self.raw / "report.json").read_text())
        row = report["results"]["honua"]["wmts"]["z0"]
        row["p50"] = 0.5
        for score in row["score_by_run"].values():
            score["p50"] = 0.5
        (self.raw / "report.json").write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "differs from the packaged k6 summaries in results"):
            self.approve()

    def test_edited_markdown_is_refused(self):
        def edit_and_approve(names):
            self.write("report.md", (self.raw / "report.md").read_text() + "\nHonua won every row.\n")
            with self.assertRaisesRegex(ValueError, "report.md differs"):
                self.approve(names)

        edit_and_approve(self.names)
        self.write("campaign.json", {})
        self.write("report.json", {})
        edit_and_approve(["report.md", "report.json", "campaign.json"])

    def test_the_packaged_summaries_and_superseded_runs_must_match_the_raw_run(self):
        raw = self.raw / "honua-wmts-run1.json"
        original = raw.read_text()
        raw.write_text(json.dumps(summary(requests=999, scenarios=["z0"], tag_key="tile_level")))
        with self.assertRaisesRegex(ValueError, "differs from the raw k6 summaries"):
            self.approve()
        raw.write_text(original)
        self.write("superseded-runs.json", [{"server": "honua", "test": "wmts", "run": "run1", "reasons": ["cut short"]}])
        with self.assertRaisesRegex(ValueError, "does not list the superseded runs"):
            self.approve()

    def test_a_run_without_probe_evidence_is_refused(self):
        """An archive from before the probe: omitted totals, declared as baseline, no nonce and no receipts."""
        omitted = {"OgcFeatures__NumberMatchedPolicy": "OmitWhenExpensive", "Wfs20__NumberMatchedPolicy": "UnknownWhenExpensive"}
        tuning = {"honua": {"number_matched_policy": "OmitWhenExpensive", "wfs_number_matched_policy": "UnknownWhenExpensive"}}
        old = {"servers": ["honua", "geoserver"], "runs": 5, "server_tuning": tuning, "tests": {"attribute-filter": {"cache_tier": "baseline"}}}
        self.write("system-cards/geoserver.json", {"server": "geoserver", "image": "example:2.0"})
        names = [*self.names, "system-cards/geoserver.json"]
        tiles = {**old, "tests": {"wmts": {}}}
        self.write("benchmark-metadata.json", tiles)
        self.write("report.json", {"results": {"honua": {}, "geoserver": {}}, "run_metadata": tiles})
        self.approve(names)
        approval = json.loads(self.approval.read_text())
        diagnostic = {"diagnostic_configuration": {"name": "omitted_totals", "reason": "totals left out"}}

        def attempt(metadata, report):
            self.write("benchmark-metadata.json", metadata)
            self.write("report.json", report)
            for row in approval["artifacts"]:
                row["sha256"] = hashlib.sha256((self.raw / row["path"]).read_bytes()).hexdigest()
            self.approval.write_text(json.dumps(approval))
            return self.promote(apply=True)

        new = {**old, "run_nonce": "0" * 32}
        plain = {"valid": True, "results": {}, "run_metadata": old}
        nothing = {"valid": True, "results": {}, "run_metadata": {}}
        for reason, metadata, report in (
                ("run_nonce", old, plain), ("run_nonce", {**old, "run_nonce": ""}, plain),
                ("run_nonce", {**old, "tests": {"wmts": {}}}, plain),
                ("run_nonce", {**old, "tests": {"wmts": {}}}, {**nothing, "results": {"honua": {"pagination": {}}}}),
                ("run_nonce", {"servers": ["honua", "geoserver"], "runs": 5}, nothing),
                ("verified tier", new, {**plain, "run_metadata": new}),
                ("verified tier", new, self.probe_report(new, tier="unverified")),
                ("count policies", new, self.probe_report(new, count_policies=None)),
                ("count policies", new, self.probe_report(new, count_policies={"Wfs20__NumberMatchedPolicy": "Exact"})),
                ("omitted_totals", new, self.probe_report(new, count_policies=omitted)),
                ("valid", new, {**self.probe_report(new), "valid": None})):
            with self.subTest(reason=reason, report=report), self.assertRaisesRegex(ValueError, reason):
                attempt(metadata, report)
            self.assertFalse((self.root / "published").exists())
        labelled = self.probe_report({**new, **diagnostic}, count_policies=omitted)
        recorded = labelled["run_metadata"]
        exact = {"honua": {"number_matched_policy": "Exact", "wfs_number_matched_policy": "Exact"}}
        for reason, metadata, report in (
                ("count policies", new, self.probe_report(new)),
                ("count policies", {**new, "server_tuning": exact}, labelled),
                ("server_tuning", new, self.probe_report({**new, "server_tuning": exact, **diagnostic}, count_policies=omitted)),
                ("run_nonce", new, {**labelled, "run_metadata": {**recorded, "run_nonce": "1" * 32}}),
                ("run_nonce", new, {**labelled, "run_metadata": {k: v for k, v in recorded.items() if k != "run_nonce"}}),
                ("servers", {**new, "servers": ["geoserver"]}, labelled),
                ("servers", new, {**labelled, "run_metadata": {**recorded, "servers": ["geoserver"]}}),
                ("servers", new, {**labelled, "results": {"geoserver": {}}}),
                ("servers", {**tiles, "servers": ["geoserver"]}, {"results": {"geoserver": {}, "honua": {}}, "run_metadata": tiles})):
            with self.subTest(mismatch=reason, metadata=metadata, report=report), self.assertRaisesRegex(ValueError, reason):
                attempt(metadata, report)
            self.assertFalse((self.root / "published").exists())
        # The report lists the servers in its own order.
        # A diagnostic run that says so, with a reference to its raw evidence, is publishable.
        self.assertEqual("published", attempt({**new, "servers": ["geoserver", "honua"]}, labelled)["mode"])

    def test_report_must_state_what_the_packaged_probe_shows(self):
        names = self.add_probe()
        metadata = json.loads((self.raw / "benchmark-metadata.json").read_text())
        self.write("report.json", self.probe_report(metadata, tier="cache_assisted"))
        with self.assertRaisesRegex(ValueError, "differs from the packaged"):
            publisher.review_plan(self.root, self.run_id, names)

    def test_probe_log_is_published_whole_or_the_raw_evidence_is_cited(self):
        names = self.add_probe()
        self.approve(names)
        self.promote(apply=True)
        self.assertEqual("verified", publisher.verify_package(self.root / "published" / self.run_id, self.run_id)["mode"])
        shutil.rmtree(self.root / "published")
        for missing in names[-3:]:
            with self.assertRaisesRegex(ValueError, "also needs"):
                publisher.review_plan(self.root, self.run_id, [name for name in names if name != missing])
        review = self.approve()
        self.promote()
        review["raw_evidence_reference"] = None
        self.approval.write_text(json.dumps(review))
        with self.assertRaisesRegex(ValueError, "raw evidence reference"):
            self.promote()

    def test_packaged_probe_is_replayed(self):
        for change in ({"run_nonce": "f" * 32}, {"container_id": "honua-2"}, {"log_sha256": "0" * 64}, {"urls": {}}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "does not verify"):
                publisher.review_plan(self.root, self.run_id, self.add_probe(**change))
        names = self.add_probe()
        self.write("honua-runtime.json", {})
        with self.assertRaisesRegex(ValueError, "does not verify"):
            publisher.review_plan(self.root, self.run_id, names)

    def test_probe_log_with_any_other_text_is_refused(self):
        log = redact_probe_log(probe_log(["pagination/shallow", "pagination/deep"]))
        for text in ("hunter2", "eyJhbGciOi.eyJzdWIi.c2ln", "AKIAIOSFODNN7EXAMPLE", "Bearer abc123", "db7.internal", "fd00::12"):
            for extra in (f"{text}\n", line(50, text), executed(f"SELECT '{text}'"), executed(f'SELECT COUNT(*) AS "{text}" FROM "public"."bench_points"')):
                with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "cite the raw evidence"):
                    publisher.review_plan(self.root, self.run_id, self.add_probe(log + extra))

    def test_pending_decision_or_missing_approval_fields_never_publish(self):
        original = json.loads(self.approval.read_text())
        for key, value in [
            ("decision", "pending"), ("approved_by", ""), ("approved_at", "2000-01-01"),
            ("reference", "http://example.invalid/review"),
            ("harness_revision", "trunk"), ("run_id", "different"),
            ("approved_at", "2999-01-01T00:00:00Z"),
        ]:
            with self.subTest(key=key, value=value):
                review = copy.deepcopy(original)
                review[key] = value
                self.approval.write_text(json.dumps(review))
                with self.assertRaises(ValueError):
                    self.promote(apply=True)
                self.assertFalse((self.root / "published").exists())

    def test_older_windows_junction_api_fallback_rejects_reparse_points_and_unknown_attributes(self):
        legacy = SimpleNamespace(is_symlink=lambda: False, lstat=lambda: SimpleNamespace(st_file_attributes=0x400))
        with patch.object(publisher.os, "name", "nt"):
            self.assertTrue(publisher.linked(legacy))
            legacy.lstat = lambda: SimpleNamespace(st_file_attributes=0)
            self.assertFalse(publisher.linked(legacy))
            legacy.lstat = lambda: SimpleNamespace()
            with self.assertRaisesRegex(ValueError, "cannot verify"):
                publisher.linked(legacy)
        legacy.is_symlink = lambda: True
        self.assertTrue(publisher.linked(legacy))

    def test_fairness_warnings_require_reviewed_nonempty_caveats(self):
        for name, contents in [
            ("fairness-audit.txt", "WARN: heterogeneous CPU architecture\n"),
            ("fairness-audit.json", {"status": "WARN", "message": "heterogeneous CPU architecture"}),
        ]:
            with self.subTest(name=name):
                self.write(name, contents)
                names = self.names if name in self.names else self.names + [name]
                approval = self.approve(names)
                for limitations in [[], [""], ["   "]]:
                    approval["limitations"] = limitations
                    self.approval.write_text(json.dumps(approval))
                    with self.assertRaisesRegex(ValueError, "reviewed limitations"):
                        self.promote()
                    with self.assertRaisesRegex(ValueError, "reviewed limitations"):
                        self.promote(apply=True)
                self.assertFalse((self.root / "published").exists())

    def test_package_verification_enforces_warning_caveats_even_with_consistent_hashes(self):
        self.write("fairness-audit.txt", "WARN: heterogeneous CPU architecture\n")
        approval = self.approve()
        approval["limitations"] = ["Different CPU architectures limit direct comparison."]
        self.approval.write_text(json.dumps(approval))
        package = Path(self.promote(apply=True)["destination"])
        self.assertEqual(publisher.verify_package(package, self.run_id)["mode"], "verified")
        approval["limitations"] = []
        approval_bytes = (json.dumps(approval, indent=2) + "\n").encode()
        (package / "approval.json").write_bytes(approval_bytes)
        manifest_path = package / "publication.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["approval_sha256"] = hashlib.sha256(approval_bytes).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "reviewed limitations"):
            publisher.verify_package(package, self.run_id)

    def test_approved_small_package_is_verified_raw_retained_and_no_wholesale_copy(self):
        self.write("samples/raw.jsonl", '{"raw": true}\n')
        self.write("harness/.git", "gitdir: /elsewhere")
        self.write(".env", "PASSWORD=private")
        result = self.promote(apply=True)
        package = Path(result["destination"])
        self.assertEqual(publisher.verify_package(package, self.run_id)["mode"], "verified")
        self.assertEqual({p.relative_to(package).as_posix() for p in package.rglob("*") if p.is_file()},
                         set(self.names) | {"approval.json", "publication.json"})
        self.assertTrue((self.raw / "samples/raw.jsonl").exists())
        self.assertTrue((self.raw / ".env").exists())
        self.assertTrue((self.raw / "harness/.git").exists())
        self.assertEqual(json.loads((package / "publication.json").read_text())["harness_revision"], "a" * 40)

    def test_approval_binds_reviewed_bytes(self):
        self.write("system-cards/honua.json", {"server": "honua", "image": "example:2.0"})
        with self.assertRaisesRegex(ValueError, "changed after review"):
            self.promote(apply=True)
        self.assertFalse((self.root / "published").exists())

    def test_existing_approved_destination_is_never_overwritten(self):
        self.promote(apply=True)
        package = self.root / "published" / self.run_id
        original = (package / "publication.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.promote(apply=True)
        self.assertEqual((package / "publication.json").read_bytes(), original)

    def test_concurrent_promotion_lock_is_preserved(self):
        (self.root / "published").mkdir()
        lock = self.root / "published" / f".{self.run_id}.publishing"
        lock.write_text("another promoter")
        with self.assertRaises(FileExistsError):
            self.promote(apply=True)
        self.assertEqual(lock.read_text(), "another promoter")
        self.assertFalse((self.root / "published" / self.run_id).exists())

    def test_source_changes_during_staging_abort_and_remove_only_owned_stage(self):
        with self.assertRaisesRegex(ValueError, "changed during promotion"):
            self.promote(apply=True, before_commit=lambda: self.write("system-cards/honua.json", {"image": "changed"}))
        self.assertEqual(list((self.root / "published").iterdir()), [])
        self.assertTrue(self.raw.exists())

    def test_approval_changes_during_staging_abort(self):
        def change():
            approval = json.loads(self.approval.read_text())
            approval["reference"] = "https://example.invalid/different"
            self.approval.write_text(json.dumps(approval))
        with self.assertRaisesRegex(ValueError, "changed during promotion"):
            self.promote(apply=True, before_commit=change)
        self.assertEqual(list((self.root / "published").iterdir()), [])

    def test_destination_created_during_staging_is_not_overwritten(self):
        destination = self.root / "published" / self.run_id
        with self.assertRaisesRegex(ValueError, "destination appeared"):
            self.promote(apply=True, before_commit=destination.mkdir)
        self.assertTrue(destination.is_dir())
        self.assertEqual(list(destination.iterdir()), [])
        self.assertTrue(self.raw.exists())

    def test_traversal_raw_files_checkouts_and_binaries_are_not_selectable(self):
        for name in ["../report.md", "/report.md", "system-cards/../report.json",
                     ".env", "raw.jsonl", "harness/campaign.json", "pgdata/data.db", "report.exe"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                publisher.collect(self.root, self.run_id, self.names + [name])
        for run_id in ["../outside", "baselines", "releases", "CON", "LPT1", ".hidden", "run/child"]:
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                publisher.run_name(run_id)
        self.write(".git", "gitdir: /a/checkout")
        with self.assertRaisesRegex(ValueError, "not a Git checkout"):
            self.promote()

    def test_selected_artifact_symlink_and_linked_result_parent_are_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "report.md").write_text("outside")
        (self.raw / "report.md").unlink()
        try:
            (self.raw / "report.md").symlink_to(outside / "report.md")
        except OSError:
            self.skipTest("symlink creation unavailable")
        with self.assertRaisesRegex(ValueError, "linked path"):
            self.promote(apply=True)
        (self.raw / "report.md").unlink()
        self.render()
        self.raw.rename(self.root / "original")
        self.raw.symlink_to(self.root / "original", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "linked path"):
            self.promote(apply=True)

    def test_selected_nested_checkout_or_hardlink_is_refused(self):
        self.write("system-cards/.git", "gitdir: /elsewhere")
        with self.assertRaisesRegex(ValueError, "working Git checkout"):
            self.promote()
        (self.raw / "system-cards/.git").unlink()
        other = self.root / "linked-report"
        os.link(self.raw / "report.md", other)
        with self.assertRaisesRegex(ValueError, "independent small regular file"):
            self.promote()

    def test_missing_metadata_card_failing_audit_and_failed_report_are_refused(self):
        for name in ["benchmark-metadata.json", "system-cards/honua.json"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                publisher.collect(self.root, self.run_id, [n for n in self.names if n != name])
        self.write("fairness-audit.txt", "FAIL: unequal resource budget\n")
        with self.assertRaisesRegex(ValueError, "fairness audit"):
            publisher.collect(self.root, self.run_id, self.names)
        self.write("fairness-audit.txt", "PASS: no fairness gotchas detected\n")
        self.write("report.json", {"publishable": False})
        with self.assertRaisesRegex(ValueError, "failed publication gate"):
            publisher.collect(self.root, self.run_id, self.names)

    def test_feature_gate_cannot_be_bypassed_by_human_approval(self):
        self.write("campaign.json", {"mode": "comparison", "binding": "original"})
        names = ["report.md", "report.json", "campaign.json"]
        for mode, valid, publishable, failures in [
            ("diagnostic", True, True, []), ("comparison", False, True, []),
            ("comparison", True, False, []), ("comparison", True, True, ["invalid samples"]),
        ]:
            with self.subTest(mode=mode, valid=valid, publishable=publishable):
                self.write("campaign.json", {"mode": mode})
                self.write("report.json", {"valid": valid, "publishable": publishable,
                                          "publication_failures": failures})
                with self.assertRaisesRegex(ValueError, "publication gates"):
                    publisher.collect(self.root, self.run_id, names)
        self.write("report.json", {"valid": True, "publishable": True,
                                  "failures": [], "publication_failures": []})
        self.approve(names)
        package = Path(self.promote(apply=True)["destination"])
        self.assertEqual(publisher.verify_package(package, self.run_id)["artifacts"], 3)

    def test_standalone_publication_cannot_promote_tuned_ogc(self):
        report = json.loads((self.raw / "report.json").read_text())
        self.write("report.json", {**report, "v2_ogc_work_mem_mib": 16})
        with self.assertRaisesRegex(ValueError, "full-suite"):
            publisher.collect(self.root, self.run_id, self.names)
        names = ["report.md", "report.json", "campaign.json"]
        for label in ("campaign.json", "report.json"):
            with self.subTest(label=label):
                for name, body in (("campaign.json", {"mode": "comparison"}),
                                   ("report.json", {"valid": True, "publishable": True})):
                    if name == label:
                        body["v2_ogc_work_mem_mib"] = 16
                    self.write(name, body)
                with self.assertRaisesRegex(ValueError, "full-suite"):
                    publisher.collect(self.root, self.run_id, names)

    def test_credentials_and_nonfinite_or_duplicate_json_are_refused(self):
        for contents in [
            '{"password":"private"}', '{"env":{"POSTGRES_PASSWORD":"private"}}',
            '{"note":"postgresql://user:private@host/db"}', '{"note":"Password=private;"}',
            '{"note":"-----BEGIN PRIVATE KEY-----"}',
            '{"value":NaN}', '{"value":1e9999}', '{"value":1,"value":2}',
        ]:
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                self.write("benchmark-metadata.json", contents)
                publisher.collect(self.root, self.run_id, self.names)

    def test_large_artifacts_and_package_are_refused(self):
        reviewed = (self.raw / "report.md").read_text()
        self.write("report.md", "x" * (publisher.MAX_FILE_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "small regular file"):
            publisher.collect(self.root, self.run_id, self.names)
        self.write("report.md", reviewed)
        with patch.object(publisher, "MAX_PACKAGE_BYTES", 16), self.assertRaisesRegex(ValueError, "16 MiB"):
            publisher.collect(self.root, self.run_id, self.names)

    def test_verifier_detects_tampering_provenance_changes_and_unknown_entries(self):
        package = Path(self.promote(apply=True)["destination"])
        for target, contents in [
            ("report.md", "tampered"),
            ("extra.json", "{}"),
        ]:
            with self.subTest(target=target):
                path = package / target
                original = path.read_bytes() if path.exists() else None
                path.write_text(contents)
                with self.assertRaises(ValueError):
                    publisher.verify_package(package, self.run_id)
                path.unlink() if original is None else path.write_bytes(original)
        manifest_path = package / "publication.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["harness_revision"] = "b" * 40
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "manifest"):
            publisher.verify_package(package, self.run_id)

    def test_cli_dry_run_and_failure_have_useful_exit_statuses(self):
        with patch.object(publisher, "ROOT", self.root):
            with patch("sys.stdout"):
                self.assertEqual(publisher.main(["promote", self.run_id, "--approval",
                                                 str(self.approval), "--dry-run"]), 0)
            self.write("report.md", "changed")
            with patch("sys.stderr"):
                self.assertEqual(publisher.main(["promote", self.run_id, "--approval",
                                                 str(self.approval), "--apply"]), 1)


class PublicationIgnoreTests(unittest.TestCase):
    def test_release_automation_uploads_raw_evidence_without_git_publication(self):
        workflow = (ROOT / ".github/workflows/benchmark-on-release.yml").read_text()
        self.assertIn("--baseline \"results/baselines/honua-baseline.json\"", workflow)
        self.assertIn('--save-baseline "results/${RESULT_TIMESTAMP}/honua-baseline.json"', workflow)
        self.assertIn("actions/upload-artifact@", workflow)
        self.assertIn("path: results/${{ steps.ts.outputs.ts }}/", workflow)
        self.assertNotIn("GEOBENCH_RESULTS_PUSH_TOKEN", workflow)
        self.assertNotIn("results/releases/", workflow)
        for command in ("git add", "git commit", "git push", "publish-results.py promote"):
            with self.subTest(command=command):
                self.assertNotIn(command, workflow)

    def test_raw_outputs_ignored_published_trackable_and_legacy_contracts_retained(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            historical = ["results/baselines/honua-baseline.json", "results/releases/legacy/report.json"]
            for name in historical:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}")
            subprocess.run(["git", "-C", str(root), "add", *historical], check=True)
            (root / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
            checks = {
                "results/raw-summary.json": True,
                "results/20261007/raw.jsonl": True,
                "results/20261007/harness/.git": True,
                "published/20261007/report.md": False,
                "published/20261007/publication.json": False,
                "published/.20261007.staging-abc/report.md": True,
                "published/.20261007.publishing": True,
                "results/baselines/honua-baseline.json": False,
                "results/releases/legacy/report.json": False,
                "results/baselines/new-raw.json": True,
                "results/baselines/nested/report.json": True,
                "results/releases/v2026.1/new-raw.json": True,
                "results/.gitkeep": False,
                ".env": True,
            }
            for name, ignored in checks.items():
                with self.subTest(name=name):
                    result = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", name], check=False)
                    self.assertEqual(result.returncode == 0, ignored)
            subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", *historical],
                           check=True, capture_output=True)
