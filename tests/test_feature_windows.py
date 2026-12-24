"""Tests for feature window evidence and opt-in retention of failed v2 OGC windows."""

import contextlib
import hashlib
import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from plugin_fixture import plugin_receipt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import feature_contract
import feature_evidence as evidence
import full_suite
import full_suite_failures
import full_suite_plan
import full_suite_preflight
import paired_features
from feature_contract import DRAIN_SECONDS, MODES, fingerprint
from geoserver_logging import expected_logging

RUNNER = runpy.run_path(str(ROOT / "scripts" / "run-feature-campaign.py"))


def write(path, value):
    path.write_text(json.dumps(value))


def sample(request, phase, *, invalid=False, drain=False, validated=False, http=False):
    tags = {"request": request, "phase": phase, "scenario": "feature"}
    def emit(metric, value):
        return json.dumps({"type": "Point", "metric": metric, "data": {"value": value, "tags": tags}}) + "\n"
    body = emit("feature_started", 1)
    tags.update(phase="drain" if drain else phase, valid="false" if invalid else "true")
    body += emit("feature_completed", 1) + emit("feature_invalid", int(invalid))
    if validated:
        body += emit("feature_validated_full", 1)
    if not drain:
        body += emit("feature_latency", 5)
        if http:
            body += emit("feature_http_req_duration", 4)
    return body


class FeatureReplayFixture:
    mixed = "mixed:vus:10"

    def setup_workload(self, protocol, key):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.directory / "pair1-honua"
        self.folder.mkdir()
        corpus = json.loads((ROOT / "config" / f"feature-corpus-{key}.json").read_text())
        corpus = feature_contract.protocol_corpus(corpus, protocol)
        self.plan = {"mode": "comparison", **MODES["comparison"], "protocol": protocol, "corpus_key": key,
                     "isolated_generator": {"sut_host": "sut"}, "corpus": corpus, "compression": "identity",
                     "validation_sample_rate": 100, "scenarios": [self.mixed, corpus["requests"][0]["id"]]}

        def sql(statement):
            if statement.startswith("SELECT json_build_array"):
                return [139.5, 35.5]
            return {"features": [{"id": 1}], "matched": 1}

        config = RUNNER["oracle"](corpus, sql)
        probe = dict(corpus, requests=[{"id": "ordering-desc", "order": "desc"}])
        config["preflight_requests"] = RUNNER["oracle"](probe, sql)["requests"]
        requests = config["requests"] + config["preflight_requests"]
        for request in requests:
            request["url"] = RUNNER["request_url"]("honua", protocol, request, "http://sut:8080", corpus=corpus)
        write(self.folder / "oracle.json", config)
        if key == "v2":
            RUNNER["share_expected_values"](self.folder, config)
        config.update(protocol=protocol, duration=1, drain=DRAIN_SECONDS, phase="warmup", vus=1,
                      scenario=requests[0]["id"], validation_sample_rate=1, require_exact_count=protocol == "ogc")
        metadata = "undefined" if protocol == "gsr" else "number"
        contract = [{"id": r["id"], "returned": 1, "expected": 1, "countMetadata": metadata,
                     "encoding": "identity"} for r in requests]
        self.attempt = {"id": self.folder.name, "server": "honua", "repetition": 1, "status": "passed",
                        "response_contract": contract, "rows": {}}
        checks = [dict(row, failure=None) for row in contract]

        def inputs(config, label):
            write(self.folder / f"{label}-input.json", config)
            write(self.folder / f"{label}-preflight.json", checks)
            write(self.folder / f"{label}.log", {"msg": "PREFLIGHT " + json.dumps(checks)})

        inputs(config, "preflight")
        config.update(duration=6, vus=10, validation_sample_rate=100)
        inputs(config, "pressure-probe")
        for label in ("pressure-probe", "bottlenecks"):
            write(self.folder / f"{label}.json", {"samples": 2, "failures": [],
                  "max_database_pressure": {"source_sessions": 6, "source_active": 4}})

        def fake_k6(config, label):
            inputs(config, label)
            slots = config["mixed"] if config["scenario"] == "mixed" else [config["scenario"]]
            raw = self.folder / f"{label}.jsonl"
            # The second weighted sample starts at iteration 101 and completes in drain.
            raw.write_text("".join(sample(slots[i % len(slots)], config["phase"], drain=i == 101, http=protocol == "gsr",
                                          validated=i in (0, 101 if len(slots) > 1 else 100))
                                   for i in range(102)))
            if protocol == "gsr":
                write(self.folder / f"{label}-status.json", {"k6_status": 0, "points_sha256": paired_features.digest(raw)})
            return raw, checks

        with contextlib.redirect_stdout(io.StringIO()):
            RUNNER["execute_windows"](self.folder, self.plan, self.attempt, config,
                                      fake_k6, SimpleNamespace(), 100, lambda: None)

    def rehash(self):
        self.attempt["artifact_sha256"] = {str(p.relative_to(self.directory)): paired_features.digest(p)
                                           for p in self.folder.iterdir()}


class V1ReplayTests(FeatureReplayFixture, unittest.TestCase):
    def setUp(self):
        self.setup_workload("ogc", "v1")

    def replay(self):
        self.rehash()
        full_suite.check_v1_ogc_preflight(self.directory, self.plan, self.attempt)
        return evidence.replay_recorded_attempt(self.directory, self.plan, self.attempt)

    def test_full_suite_checks_the_v1_endpoint_and_enables_window_replay(self):
        job = full_suite_plan.feature_job("ogc", "v1")
        job["scenarios"] = {key: 10 for key in self.plan["scenarios"]}
        self.plan.update(order=[["honua"]], calibration={group: [] for group in paired_features.GROUPS})
        report = {"publishable": True, "publication_failures": []}
        write(self.directory / "report.json", report)

        def verify():
            self.rehash()
            write(self.directory / "attempts.json", [self.attempt])
            with (patch.object(full_suite, "feature_plan", return_value=self.plan),
                  patch.object(full_suite, "check_query_runtime"), patch.object(full_suite, "check_query_streams"),
                  patch.object(paired_features, "verify_calibrations"), patch.object(paired_features, "verify_attempts"),
                  patch.object(evidence, "report", return_value=report) as audit):
                self.assertEqual(full_suite.feature(self.directory, {job["id"]: job}), job["id"])
                self.assertIs(audit.call_args.kwargs["verify_v1_ogc"], True)

        verify()
        path = self.folder / "preflight-input.json"
        config = json.loads(path.read_text())
        request = config["preflight_requests"][0]
        request["url"] = request["url"].replace("sut:8080", "other:8080")
        write(path, config)
        with self.assertRaisesRegex(ValueError, "incorrect measurement endpoint"):
            verify()

    def test_replays_inline_oracle_and_drained_windows_without_v2_exit_receipts(self):
        self.assertEqual(self.replay(), {})
        oracle = self.folder / "oracle.json"
        source = json.loads(oracle.read_text())
        source["requests"][0]["expected"]["matched"] += 1
        write(oracle, source)
        with self.assertRaisesRegex(ValueError, "inline database oracle"):
            self.replay()

    def test_rejects_rehashed_ambiguous_timed_inputs_and_raw_samples(self):
        for suffix, field, replacement, message in [
            ("-input.json", '"vus": 10', '"vus": 100, "vus": 10', "duplicate"),
            ("-preflight.json", '"returned": 1', '"returned": 0, "returned": 1', "duplicate"),
            (".jsonl", '"value": 1', '"value": 0, "value": 1', "duplicate"),
            (".jsonl", '"value": 1', '"value": true', "Invalid sample"),
            (".jsonl", '"value": 1', '"value": 1e999', "non-finite"),
        ]:
            with self.subTest(suffix=suffix, replacement=replacement):
                path = self.folder / ("equality-measurement" + suffix)
                original = path.read_text()
                self.assertIn(field, original)
                path.write_text(original.replace(field, replacement, 1))
                with self.assertRaisesRegex(ValueError, message):
                    self.replay()
                path.write_text(original)

    def test_rejects_missing_or_wrong_drain_samples_even_when_summary_is_unchanged(self):
        for phase in ("warmup", "measurement"):
            with self.subTest(phase=phase):
                raw = self.folder / f"{self.mixed}-{phase}.jsonl"
                records = raw.read_text()
                raw.write_text("".join(line for line in records.splitlines(keepends=True)
                                       if not ("feature_validated_full" in line and "drain" in line)))
                with self.assertRaisesRegex(ValueError, "full validation sample"):
                    self.replay()
                raw.write_text(records.replace(sample("bbox-medium", phase, drain=True, validated=True),
                                               sample("equality", phase, drain=True, validated=True)))
                with self.assertRaisesRegex(ValueError, "Request mix"):
                    self.replay()
                raw.write_text(records)

    def test_rejects_rehashed_schedule_and_semantic_drift(self):
        for name in ("pressure-probe", "equality-warmup", f"{self.mixed}-measurement"):
            with self.subTest(name=name):
                path = self.folder / f"{name}-input.json"
                config = json.loads(path.read_text())
                write(path, dict(config, validation_sample_rate=1000))
                with self.assertRaisesRegex(ValueError, "input differs"):
                    self.replay()
                write(path, config)
        path = self.folder / "equality-measurement-preflight.json"
        checks = json.loads(path.read_text())
        checks[-1]["failure"] = "ignored ordering"
        write(path, checks)
        with self.assertRaisesRegex(ValueError, "semantic preflight"):
            self.replay()


class GsrReplayTests(FeatureReplayFixture, unittest.TestCase):
    def test_v1_gsr_pairs_bind_the_boundary_box_even_when_the_answer_is_unchanged(self):
        self.setup_workload("gsr", "v1")
        corpus = self.plan["corpus"]
        config = full_suite.load(self.folder / "preflight-input.json")
        original = full_suite_failures.gsr_oracle(self.folder, False, config)
        probe = next(r for r in config["requests"] if "boundary_id" in r)
        spec = next(r for r in corpus["requests"] if "boundary_id" in r)

        def geoserver_oracle():
            for request in config["requests"] + config["preflight_requests"]:
                request["url"] = feature_contract.request_url(
                    "geoserver", "gsr", request, "http://sut:8090", corpus["limit"], corpus)
            write(self.folder / "oracle.json", config)
            full_suite_preflight.preflight_query(corpus, "geoserver", "gsr", probe, spec, None, 0)
            return full_suite_failures.gsr_oracle(self.folder, False, config)

        self.assertEqual(geoserver_oracle(), original)
        x, y = probe["bbox"][:2]
        x -= 0.0000005  # The same point now lies off the western boundary.
        probe["bbox"] = [x, y, x + 0.000001, y + 0.000001]
        self.assertNotEqual(geoserver_oracle(), original)

    def test_measured_gsr_checks_fixture_streams_and_raw_preflight_logs(self):
        self.setup_workload("gsr", "v1")
        job = full_suite_plan.feature_job("gsr", "v1")
        job["scenarios"] = {key: 10 for key in self.plan["scenarios"]}
        self.plan.update(order=[["honua"]], calibration={group: [] for group in paired_features.GROUPS})
        report = {"publishable": True, "publication_failures": []}
        write(self.directory / "report.json", report)

        def verify():
            self.rehash()
            write(self.directory / "attempts.json", [self.attempt])
            with (patch.object(full_suite, "feature_plan", return_value=self.plan),
                  patch.object(full_suite, "gsr_inputs"),
                  patch.object(full_suite, "check_query_runtime") as runtime,
                  patch.object(full_suite, "check_query_streams") as streams,
                  patch.object(paired_features, "verify_calibrations"), patch.object(paired_features, "verify_attempts"),
                  patch.object(evidence, "report", return_value=report)):
                self.assertEqual(full_suite.feature(self.directory, {job["id"]: job}), job["id"])
                runtime.assert_called_once_with(self.directory, self.plan, [self.attempt])
                streams.assert_called_once_with(self.directory, self.plan, [self.attempt])

        verify()
        for label in ("pressure-probe", f"{self.mixed}-warmup", f"{self.mixed}-measurement"):
            path = self.folder / f"{label}.log"
            original = path.read_text()
            path.write_text(original + '\n{"msg":"PREFLIGHT []"}')
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "multiple honua preflight"):
                verify()
            path.write_text(original)

    def replay(self):
        self.rehash()
        full_suite.check_gsr_preflight(self.directory, self.plan, self.attempt)
        return evidence.replay_recorded_attempt(self.directory, self.plan, self.attempt)

    def test_requires_complete_successful_scheduled_preflight(self):
        for key in ("v1", "v2"):
            with self.subTest(key=key):
                self.setup_workload("gsr", key)
                self.assertEqual(self.replay(), {})
                path = self.folder / "preflight-input.json"
                config = json.loads(path.read_text())
                write(path, dict(config, validation_sample_rate=100))
                with self.assertRaisesRegex(ValueError, "unexpected GSR preflight settings"):
                    self.replay()
                write(path, config)
                path = self.folder / "preflight-preflight.json"
                checks = json.loads(path.read_text())
                checks[-1]["failure"] = "wrong order"
                write(path, checks)
                with self.assertRaisesRegex(ValueError, "inconsistent honua preflight"):
                    self.replay()
                write(self.folder / "preflight.log", {"msg": "PREFLIGHT " + json.dumps(checks)})
                with self.assertRaisesRegex(ValueError, "failed measurement preflight"):
                    self.replay()

    def test_replays_raw_windows_transfer_receipt_and_both_validation_schedules(self):
        for key, phase in (("v1", "warmup"), ("v2", "measurement")):
            with self.subTest(key=key, phase=phase):
                self.setup_workload("gsr", key)
                label = f"{self.mixed}-{phase}"
                status = self.folder / f"{label}-status.json"
                raw = self.folder / f"{label}.jsonl"
                records = raw.read_text()
                for metric, reason in (("feature_validated_full", "full validation sample"),
                                       ("feature_http_req_duration", "HTTP durations")):
                    raw.write_text("".join(line for line in records.splitlines(keepends=True)
                                           if metric not in line or (metric == "feature_validated_full" and "drain" not in line)))
                    write(status, {"k6_status": 0, "points_sha256": paired_features.digest(raw)})
                    with self.assertRaisesRegex(ValueError, reason):
                        self.replay()
                raw.write_text(records)
                for code, digest in ((99, paired_features.digest(raw)), (0, "0" * 64)):
                    write(status, {"k6_status": code, "points_sha256": digest})
                    with self.assertRaisesRegex(ValueError, "unsafe window"):
                        self.replay()
                write(status, {"k6_status": 0, "points_sha256": paired_features.digest(raw)})
                path = self.folder / f"{label}-input.json"
                write(path, dict(json.loads(path.read_text()), validation_sample_rate=1000))
                with self.assertRaisesRegex(ValueError, "input differs"):
                    self.replay()

    def test_comparison_report_rejects_an_inconsistent_warmup(self):
        self.setup_workload("gsr", "v1")
        self.plan.update(servers=["honua"], binding="test", profile="baseline")
        self.attempt["rows"][self.mixed]["warmup"]["throughput"] += 1
        self.rehash()
        with patch.object(evidence, "calibration_failures", return_value=[]):
            report = evidence.report(self.directory, self.plan, [self.attempt], write=False)
        self.assertFalse(report["publishable"])
        self.assertTrue(any("mismatched raw scenario" in failure for failure in report["failures"]))


class RecordWindowTests(unittest.TestCase):
    target = "mixed:vus:100"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.job = full_suite_plan.feature_job("ogc", "v2")
        corpus = json.loads((ROOT / "config" / "feature-corpus-v2.json").read_text())
        self.plan = {
            "mode": "comparison", **MODES["comparison"], "record_invalid_windows": True,
            "isolated_generator": {"present": True}, "protocol": "ogc", "corpus_key": "v2",
            "corpus": corpus, "servers": ["honua", "geoserver"], "reuse_fixture": False,
            "compression": "identity", "number_matched_policy": "Exact", "validation_sample_rate": 100,
            "profile": "test", "binding": "test", "scenarios": list(self.job["scenarios"]),
            "effective_compose": {s: {"services": {f"postgis-{s}": {"command": ["postgres"]}}}
                                  for s in paired_features.SERVERS},
        }
        self.base = {"drain": DRAIN_SECONDS, "compression": "identity", "protocol": "ogc",
                     "require_exact_count": True, "mixed": corpus["mixed"], "requests": corpus["requests"],
                     "preflight_requests": [{"id": "ordering-desc"}]}
        self.contract = [
            {"id": request["id"], "returned": 100, "expected": 100, "countMetadata": "number", "encoding": "identity"}
            for request in self.base["requests"] + self.base["preflight_requests"]
        ]
        self.checks = [dict(row, failure=None) for row in self.contract]

    def execute(self, server="geoserver", rep=1, *, bad=(), mutation=None, drain_sample=None):
        name = f"pair{rep}-{server}"
        folder = self.directory / name
        folder.mkdir()
        database = {"settings": {"work_mem": "4096"}}
        write(folder / "database.json", database)
        write(folder / "compose.json", self.plan["effective_compose"][server])
        attempt = {"id": name, "server": server, "repetition": rep, "status": "passed",
                   "database_fingerprint": fingerprint(database),
                   "response_contract": self.contract, "rows": {}}
        for filename in ("runtime.json", "oracle.json", "source-query.log", "source-query.json",
                         "telemetry.jsonl", "plugins.json", "effective-store.json"):
            write(folder / filename, {})
        write(folder / "plugins.json", plugin_receipt())
        if server == "geoserver":
            for when in ("before", "after"):
                write(folder / f"geoserver-logging-{when}.json", expected_logging())
        for phase in ("preflight", "pressure-probe"):
            write(folder / f"{phase}-input.json", self.base)
            write(folder / f"{phase}-preflight.json", self.checks)
        for phase in ("pressure-probe", "bottlenecks"):
            write(folder / f"{phase}.json", {"samples": 2, "failures": [],
                                            "max_database_pressure": {"source_sessions": 6, "source_active": 4}})
        self.calls = []

        def fake_k6(config, label):
            self.calls.append(label)
            write(folder / f"{label}-input.json", config)
            write(folder / f"{label}-preflight.json", self.checks)
            scenario, phase = config["scenario"], config["phase"]
            requests = list(config["mixed"]) if scenario == "mixed" else [scenario]
            offset = config.get("mixed_validation_offset", 0)
            if "mixed_validation_design" in self.plan and scenario == "mixed" and phase == "measurement":
                requests *= 11
            records = "".join(sample(request, phase, invalid=label in bad and i == 0,
                                     drain=label == drain_sample and i == 109,
                                     validated=(i in (offset, 100 + (offset + 1) % 10)
                                                and evidence.balanced_calibration(self.plan)))
                              for i, request in enumerate(requests))
            records += sample(requests[0], phase, drain=True)
            raw = folder / f"{label}.jsonl"
            raw.write_text(records)
            status = folder / f"{label}-status.json"
            write(status, {"k6_status": 99 if label in bad else 0,
                           "points_sha256": hashlib.sha256(raw.read_bytes()).hexdigest()})
            if mutation:
                mutation(folder, label)
                if mutation.__name__ in ("bad_clock", "cancellation"):
                    write(status, dict(json.loads(status.read_text()), points_sha256=hashlib.sha256(raw.read_bytes()).hexdigest()))
            return raw, self.checks

        with contextlib.redirect_stdout(io.StringIO()):
            RUNNER["execute_windows"](folder, self.plan, attempt, self.base.copy(),
                                      fake_k6, SimpleNamespace(), 100, lambda: None)
        attempt["artifact_sha256"] = {f"{name}/{f.name}": hashlib.sha256(f.read_bytes()).hexdigest()
                                      for f in folder.iterdir()}
        if bad:
            attempt["status"] = "invalid_measurements"
        return attempt

    def mixed_smoke(self):
        self.plan.pop("record_invalid_windows")
        self.plan.update(mode="diagnostic", scenarios=[self.target],
                         **RUNNER["smoke_schedule"]("v2", "ogc", sample_rate=100, scenarios=[self.target]))

    @patch.object(evidence, "validate_source_trace", return_value={})
    def test_mixed_smoke_replays_phase_coverage_without_counting_drain(self, _trace):
        self.mixed_smoke()
        slots = self.base["mixed"]

        def short_window(folder, label):
            phase = label.rsplit("-", 1)[1]
            # The third sample is scheduled correctly, but completes during drain.
            records = "".join(sample(slots[i % 10], phase, validated=i in (0, 101, 202),
                                     drain=i == 202, http=i == 0) for i in range(203))
            (folder / f"{label}.jsonl").write_text(records)

        attempt = self.execute(mutation=short_window)
        row = attempt["rows"][self.target]
        for result in (row, row["warmup"]):
            self.assertEqual({slots[0]: 2}, result["full_validation_counts"])
            self.assertEqual(sorted(set(slots) - {slots[0]}), result["missing_full_validation"])
            self.assertNotIn("http_req_duration_ms", result)
        self.assertEqual([], evidence._check_attempt(self.directory, self.plan, False, attempt)[0])
        row["missing_full_validation"] = []
        row["warmup"]["full_validation_counts"][slots[2]] = 1
        errors = evidence._check_attempt(self.directory, self.plan, False, attempt)[0]
        self.assertIn("mismatched warmup", str(errors))
        self.assertIn("mismatched raw scenario", str(errors))

    def test_mixed_smoke_rejects_missing_samples_and_incorrect_weights(self):
        self.mixed_smoke()
        with self.assertRaisesRegex(ValueError, "full validation sample"):
            self.execute()  # All request types appear, but the scheduled sample is absent.

        def skew(folder, label):
            phase = label.rsplit("-", 1)[1]
            slots = list(self.base["mixed"])
            if phase == "measurement":
                slots[1] = slots[2]  # All request types still appear.
            (folder / f"{label}.jsonl").write_text(
                "".join(sample(request, phase, validated=i == 0) for i, request in enumerate(slots)))

        with self.assertRaisesRegex(ValueError, "Request mix"):
            self.execute(server="honua", mutation=skew)

    def test_mixed_smoke_preserves_legacy_and_other_sampling_schedules(self):
        self.mixed_smoke()
        self.plan.pop("diagnostic_mixed_evidence")
        self.assertNotIn("full_validation_counts", self.execute()["rows"][self.target])
        for rate, scenario in ((1, self.target), (100, "mixed:rate:10"), (100, "parcel-equality")):
            schedule = RUNNER["smoke_schedule"]("v2", "ogc", sample_rate=rate, scenarios=[scenario])
            self.assertNotIn("diagnostic_mixed_evidence", schedule)

    @patch.object(evidence, "validate_source_trace", return_value={})
    def test_production_logging_requires_both_attempt_local_receipts_and_rechecks_values(self, _trace):
        attempt = self.execute()
        hashes = attempt["artifact_sha256"]

        def replay():
            return evidence._check_attempt(self.directory, self.plan, True, attempt)[0]

        self.assertEqual([], replay())
        for when in ("before", "after"):
            key = f"{attempt['id']}/geoserver-logging-{when}.json"
            path = self.directory / key
            original = path.read_bytes()
            digest = hashes.pop(key)
            # A matching basename from another arm is not this attempt's evidence.
            alias = f"other/{path.name}"
            (self.directory / "other").mkdir(exist_ok=True)
            (self.directory / alias).write_bytes(original)
            hashes[alias] = digest
            with self.subTest(when=when, problem="arm"):
                self.assertIn("logging", str(replay()))
            del hashes[alias]
            write(path, dict(expected_logging(), level="DEFAULT_LOGGING"))
            hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
            with self.subTest(when=when, problem="rehashed drift"):
                self.assertIn("logging", str(replay()))
            path.write_bytes(original)
            hashes[key] = digest
        self.assertEqual([], replay())

    def test_ogc_v2_optional_http_requires_the_valid_latency_mix(self):
        folder = self.directory / self.execute()["id"]
        raw = folder / f"{self.target}-measurement.jsonl"
        status = folder / f"{self.target}-measurement-status.json"
        mix = self.base["mixed"]

        def replay(records, code=0):
            raw.write_text(records)
            write(status, {"k6_status": code, "points_sha256": paired_features.digest(raw)})
            return evidence.summarize_window(folder, self.plan, self.contract, self.target, "measurement")

        tail = "".join(sample(request, "measurement", http=True) for request in mix[1:])
        tail += sample(mix[0], "measurement", drain=True)
        first = sample(mix[0], "measurement", validated=True, http=True)
        expected = replay(first + tail)
        self.assertEqual(4, expected.pop("http_req_duration_ms")["p95"])
        self.assertEqual([], expected["failures"])

        missing = sample(mix[0], "measurement", validated=True)
        self.assertEqual(expected, replay(missing + tail))
        self.assertEqual(expected, replay(first + first.splitlines(keepends=True)[-1] + tail))
        for metric, field, value in (("feature_http_req_duration", "request", mix[2]),
                                     ("feature_http_req_duration", "phase", "drain"),
                                     ("feature_http_req_duration", "valid", "false"),
                                     ("feature_http_req_duration", "scenario", "other"),
                                     ("feature_latency", "scenario", "other")):
            with self.subTest(metric=metric, field=field):
                points = [json.loads(line) for line in first.splitlines()]
                timing = next(point for point in points if point["metric"] == metric)
                timing["data"]["tags"][field] = value
                self.assertEqual(expected, replay("".join(json.dumps(p) + "\n" for p in points) + tail))

        # A failed request may have no HTTP timing. Retain its failure and the complete valid sample.
        failed = replay(sample(mix[0], "measurement", validated=True, invalid=True) + tail, 99)
        self.assertEqual(1, failed["counts"]["invalid"])
        self.assertTrue(failed["failures"])
        self.assertEqual(4, failed["http_req_duration_ms"]["p95"])

    def test_ogc_exit_status_requires_one_integer(self):
        attempt = self.execute()
        folder = self.directory / attempt["id"]
        path = folder / f"{self.target}-measurement-status.json"
        original = path.read_text()
        for raw in ('"k6_status": 99, "k6_status": 0', '"k6_status": false', '"k6_status": 0.0'):
            with self.subTest(raw=raw):
                path.write_text(original.replace('"k6_status": 0', raw))
                with self.assertRaisesRegex(ValueError, "duplicate|unsafe window"):
                    evidence.summarize_window(folder, self.plan, self.contract, self.target, "measurement")

    def remote_window(self, label, *, protocol="ogc", record=False, status=0, transfer="ok", failure=None):
        config = {"protocol": protocol, "duration": 1, "requests": [{"id": "page"}], "record_invalid_windows": record}
        checks = [{"id": "page", "failure": failure}]
        self.payload = b'{"point":1}\n{"point":2}\n'
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self.commands = []
        self.errors = io.StringIO()

        def fake_run(command, **kwargs):
            self.commands.append(command)
            if command[-1].startswith("docker run"):
                kwargs["stdout"].write(json.dumps({"msg": "PREFLIGHT " + json.dumps(checks)}) + "\n")
                if transfer == "interrupt":
                    raise KeyboardInterrupt
                return SimpleNamespace(returncode=status)
            if command[0] == "scp" and command[-2].startswith("test:"):
                if transfer == "missing":
                    raise subprocess.CalledProcessError(1, command)
                target = Path(command[-1])
                target.write_bytes(self.payload[:12] if transfer == "truncated" else self.payload)
                if transfer == "failed" and kwargs["check"]:
                    raise subprocess.CalledProcessError(1, command)
            return SimpleNamespace(returncode=0)

        def digest(command, **kwargs):
            self.commands.append(command)
            self.assertIn("sha256sum", command[-1])
            self.assertIn(f"/results/{label}.jsonl", command[-1])
            if transfer == "timeout":
                raise subprocess.TimeoutExpired("ssh", 60)
            return self.digest + "  -\n" + ("extra\n" if transfer == "malformed" else "")

        with patch.object(subprocess, "run", side_effect=fake_run), \
                patch.object(subprocess, "check_output", side_effect=digest), contextlib.redirect_stderr(self.errors):
            RUNNER["run_remote_k6"]({"generator_host": "test"}, "image", {"cpus": 8, "memory_bytes": 4096},
                                    self.directory, self.directory, config, label)

    def test_remote_windows_require_fresh_complete_point_transfer(self):
        for label, protocol, record, transfer, error in [
            ("mixed:vus:10-warmup", "ogc", True, "failed", subprocess.CalledProcessError),
            ("page-measurement", "ogc", False, "failed", subprocess.CalledProcessError),
            ("page-isolated-warmup", "ogc", False, "truncated", ValueError),
            ("pressure-probe", "gsr", False, "timeout", subprocess.TimeoutExpired),
            ("preflight", "gsr", False, "failed", subprocess.CalledProcessError),
            ("map-measurement", "wms", False, "malformed", ValueError),
            ("page-warmup", "ogc", True, "interrupt", KeyboardInterrupt),
        ]:
            with self.subTest(label=label, transfer=transfer):
                with self.assertRaises(error):
                    self.remote_window(label, protocol=protocol, record=record, transfer=transfer)
                self.assertFalse((self.directory / f"{label}.jsonl").exists())
                self.assertFalse((self.directory / f"{label}-status.json").exists())
                stage = self.commands[0][-1].split()[-1]
                self.assertIn("mkdir -m 700", self.commands[0][-1])
                self.assertFalse(any("rm -rf" in cmd[-1] for cmd in self.commands))
                self.assertIn("docker rm -f " + Path(stage).name, self.commands[-1][-1])
                self.assertIn(Path(stage).name, self.errors.getvalue())
                self.assertIn(label + ".jsonl", self.errors.getvalue())

    def test_verified_transfer_preserves_status_selection_and_threshold_semantics(self):
        for label, protocol, record, status, receipt in [
            ("page-warmup", "ogc", False, 0, False),
            ("page-isolated-measurement", "ogc", False, 0, False),
            ("mixed:vus:10-measurement", "ogc", True, 99, True),
            ("page-measurement", "gsr", False, 0, True),
            ("preflight", "gsr", False, 0, False),
            ("map-measurement", "wms", False, 0, True),
        ]:
            with self.subTest(label=label):
                self.remote_window(label, protocol=protocol, record=record, status=status)
                self.assertEqual((self.directory / f"{label}.jsonl").read_bytes(), self.payload)
                self.assertTrue(any("sha256sum" in cmd[-1] for cmd in self.commands))
                self.assertIn("rm -rf", self.commands[-1][-1])
                path = self.directory / f"{label}-status.json"
                self.assertEqual(path.exists(), receipt)
                if receipt:
                    self.assertEqual(json.loads(path.read_text()), {"k6_status": status, "points_sha256": self.digest})

    def test_unconfirmed_remote_exit_never_installs_a_matching_prefix(self):
        root = self.directory
        for status in (255, -15, 137, 1):
            with self.subTest(status=status):
                self.directory = root / str(status)
                self.directory.mkdir()
                label = f"aborted-{status}-measurement"
                with self.assertRaises(ValueError):
                    self.remote_window(label, protocol="gsr", status=status, failure="wrong page")
                self.assertFalse(any(c[0] == "scp" and c[-2].startswith("test:") for c in self.commands))
                self.assertFalse((self.directory / f"{label}.jsonl").exists())
                self.assertFalse((self.directory / f"{label}-status.json").exists())
                self.assertEqual(json.loads((self.directory / f"{label}-preflight.json").read_text()),
                                 [{"id": "page", "failure": "wrong page"}])
                stage = self.commands[0][-1].split()[-1]
                self.assertIn("docker rm -f " + Path(stage).name, self.commands[-1][-1])
                self.assertFalse(any("rm -rf" in cmd[-1] for cmd in self.commands))
                self.assertIn(stage, self.errors.getvalue())

    def test_missing_stream_still_preserves_failed_semantic_preflight(self):
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            self.remote_window("preflight", protocol="gsr", status=99, transfer="missing", failure="wrong page")
        self.assertEqual(json.loads((self.directory / "preflight-preflight.json").read_text()),
                         [{"id": "page", "failure": "wrong page"}])
        self.assertEqual(json.loads((self.directory / "coverage-gaps.json").read_text()),
                         [{"request": "page", "reason": "wrong page"}])
        self.assertFalse(any("rm -rf" in cmd[-1] for cmd in self.commands))

        evidence = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        with self.assertRaisesRegex(ValueError, "existing"):
            self.remote_window("preflight", protocol="gsr")
        self.assertFalse(self.commands)
        self.assertEqual({p.name: p.read_bytes() for p in self.directory.iterdir()}, evidence)

    def test_preexisting_stream_or_receipt_refused_before_staging(self):
        for label, filename in [("a", "a.jsonl"), ("b", "b.jsonl"), ("c", "c-status.json"), ("d", "d.log"),
                                ("e", "e-preflight.json"), ("f", "coverage-gaps.json")]:
            with self.subTest(label=label):
                path = self.directory / filename
                if label in {"a", "d", "f"}:
                    path.write_text("existing")
                else:
                    path.symlink_to("missing")
                with self.assertRaisesRegex(ValueError, "existing"):
                    self.remote_window(label, protocol="gsr")
                self.assertFalse(self.commands)
                self.assertTrue(path.is_symlink() or path.read_text() == "existing")

    @patch.object(evidence, "calibration_sample_failures", return_value=[])
    def test_both_calibration_thresholds_apply_to_recording_mode(self, _sample):
        controls = {"binding": "test", "local_generator_identity": "local", "isolated_generator_identity": "remote"}
        for metric in ("p95", "throughput"):
            for value, expected in ((95, True), (105, True), (94.9, False), (105.1, False)):
                with self.subTest(metric=metric, value=value):
                    for group in paired_features.GROUPS:
                        controls[group] = [{"p95": 100, "throughput": 100, "sha256": f"{group}-{i}"} for i in range(3)]
                    for sample in controls["observer_on"]:
                        sample[metric] = value
                    failures = evidence.calibration_failures(controls, self.plan["binding"])
                    self.assertEqual(not failures, expected, failures)

    def test_explicit_opt_in_only_for_complete_v2_ogc_comparison(self):
        self.assertTrue(evidence.record_invalid_windows(self.plan))
        self.assertIn("--record-invalid-windows", self.job["argv"])
        for protocol, corpus in (("gsr", "v2"), ("ogc", "v1")):
            self.assertNotIn("--record-invalid-windows", full_suite_plan.feature_job(protocol, corpus)["argv"])
        for field, value in {
            "record_invalid_windows": False, "isolated_generator": None, "servers": ["honua"],
            "corpus_key": "v1", "protocol": "gsr", "smoke": True, "reuse_fixture": True,
            "scenarios": self.plan["scenarios"][:-1], "repetitions": 4, "measurement": 119,
            "number_matched_policy": "Omit", "validation_sample_rate": 99, "mode": "diagnostic"
        }.items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                evidence.record_invalid_windows({**self.plan, field: value})
        del self.plan["record_invalid_windows"]
        self.assertFalse(evidence.record_invalid_windows(self.plan))
        self.assertFalse(evidence.completed_attempt({"status": "invalid_measurements"}, self.plan))
        with self.assertRaisesRegex(ValueError, "Warmup failed"):
            self.execute(bad=["mixed:vus:10-warmup"])
        self.assertEqual(self.calls, ["mixed:vus:10-warmup"])

    def test_shared_infrastructure_failures_stop_before_any_further_windows(self):
        def missing_preflight(folder, label):
            write(folder / f"{label}-preflight.json", self.checks[:-1])

        def interrupted(folder, label):
            write(folder / f"{label}-status.json", {"k6_status": 137})

        def status_disagrees(folder, label):
            write(folder / f"{label}-status.json", {"k6_status": 0})

        def truncated(folder, label):
            raw = folder / f"{label}.jsonl"
            raw.write_text("".join(raw.read_text().splitlines(True)[:-3]))

        def cancellation(folder, label):
            raw = folder / f"{label}.jsonl"
            raw.write_text("\n".join(raw.read_text().splitlines()[:-2]))

        def bad_clock(folder, label):
            with (folder / f"{label}.jsonl").open("a") as output:
                output.write(json.dumps({"type": "Point", "metric": "http_req_duration", "data": {"value": -1}}))

        for n, mutation in enumerate([missing_preflight, interrupted, status_disagrees, cancellation, bad_clock, truncated], 1):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.execute(rep=n, bad=["mixed:vus:10-warmup"], mutation=mutation)
            self.assertEqual(self.calls, ["mixed:vus:10-warmup"])

    def test_shared_calibration_gate_before_window_execution(self):
        with patch.object(paired_features, "verify_calibrations", side_effect=ValueError("stale calibration")) as check:
            with self.assertRaisesRegex(ValueError, "stale calibration"):
                RUNNER["gate_comparison"](self.directory, self.plan)
            check.assert_called_once_with(self.directory, self.plan)
        with self.assertRaises((FileNotFoundError, ValueError)):
            RUNNER["gate_comparison"](self.directory, self.plan)

    @patch.object(evidence, "validate_source_trace", return_value={})
    @patch.object(evidence, "calibration_failures", return_value=[])
    def test_mixed_validation_rotates_by_pair_and_requires_measured_coverage(self, _calibration, _trace):
        self.plan.update(calibration_design=evidence.BALANCED_DESIGN,
                         mixed_validation_design="paired-slot-rotation-v1")
        attempts = []
        for rep, order in enumerate(paired_features.ORDER, 1):
            for server in order:
                drain = self.target + "-measurement" if (rep, server) == (5, "geoserver") else None
                attempt = self.execute(server, rep, drain_sample=drain)
                attempts.append(attempt)
                folder = self.directory / attempt["id"]
                for label in self.calls:
                    config = json.loads((folder / f"{label}-input.json").read_text())
                    if label.startswith("mixed:") and label.endswith("-measurement"):
                        self.assertEqual(config["mixed_validation_offset"], (rep - 1) * 2)
                    else:
                        self.assertNotIn("mixed_validation_offset", config)
        result = evidence.report(self.directory, self.plan, attempts, write=False)
        self.assertTrue(result["accounted"], result["failures"])
        self.assertFalse(result["publishable"])
        self.assertEqual(result["invalid_scenarios"], {
            self.target: ["geoserver: missing full validation during measurement for buffer-distance"]})
        eligible = set(self.plan["scenarios"]) - {self.target}
        self.assertEqual(set(result["scenarios"]), eligible)
        self.assertEqual({p["scenario"] for p in result["paired_ratios"]}, eligible)
        paired_features.verify_attempts(self.directory, result, paired_features.ORDER, "ogc", allow_accounted=True)
        with self.assertRaisesRegex(ValueError, "input differs"):
            evidence.summarize_window(folder, self.plan, self.contract, self.target, "measurement", repetition=4)
        with self.assertRaisesRegex(ValueError, "repetition"):
            evidence.summarize_window(folder, self.plan, self.contract, self.target, "measurement", repetition=True)
        write(folder / "preflight-input.json", dict(self.base, mixed_validation_offset=8))
        with self.assertRaisesRegex(ValueError, "input differs"):
            evidence.summarize_window(folder, self.plan, self.contract, self.target, "measurement", repetition=5)

    @patch.object(evidence, "validate_source_trace", return_value={})
    @patch.object(evidence, "calibration_failures", return_value=[])
    def test_complete_evidence_excludes_failed_scenarios_and_withholds_shared_failures(self, calibration, _trace):
        attempts = []
        for rep, order in enumerate(paired_features.ORDER, 1):
            for server in order:
                bad = [self.target + "-measurement", "empty-warmup"] if rep == 1 and server == "geoserver" else []
                attempt = self.execute(server=server, rep=rep, bad=bad)
                self.assertEqual(len(self.calls), 30)
                attempts.append(attempt)

        def report():
            return evidence.report(self.directory, self.plan, attempts, write=False)

        result = report()
        self.assertTrue(result["accounted"], result["failures"])
        self.assertFalse(result["valid"])
        self.assertFalse(result["publishable"])
        self.assertEqual(result["invalid_scenarios"], {
            self.target: ["pair1-geoserver measurement: 1 invalid responses"],
            "empty": ["pair1-geoserver warmup: 1 invalid responses"],
        })
        eligible = set(self.plan["scenarios"]) - {self.target, "empty"}
        self.assertEqual(set(result["scenarios"]), eligible)
        self.assertEqual({p["scenario"] for p in result["paired_ratios"]}, eligible)
        self.assertEqual(len(result["paired_ratios"]), 5 * len(eligible))
        with self.assertRaises(ValueError):
            paired_features.verify_attempts(self.directory, result, paired_features.ORDER, "ogc")
        paired_features.verify_attempts(self.directory, result, paired_features.ORDER, "ogc", allow_accounted=True)
        calibration.return_value = ["calibration failed"]
        failed = report()
        self.assertFalse(failed["accounted"])
        self.assertFalse(failed["paired_ratios"])
        self.assertFalse(failed["scenarios"])
        calibration.return_value = []
        removed = attempts.pop()
        self.assertFalse(report()["accounted"])
        attempts.append(removed)
        attempts[1]["status"] = "passed"
        self.assertFalse(report()["accounted"])
        attempts[1]["status"] = "invalid_measurements"
        del attempts[1]["artifact_sha256"]["pair1-geoserver/empty-warmup-status.json"]
        self.assertFalse(report()["accounted"])
