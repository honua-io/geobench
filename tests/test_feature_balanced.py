"""Exercise the rotating controls from fixture setup through offline replay."""

import contextlib
import gzip
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from plugin_fixture import plugin_receipt, seal_logging

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import feature_control_review as review
import feature_evidence as evidence
import feature_samples
import full_suite
import full_suite_plan
import paired_features as paired
from feature_contract import MODES, fingerprint

spec = importlib.util.spec_from_file_location("collector", ROOT / "scripts/run-observer-calibration.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


def stream(slots, total, phase, p95, drain_last=False):
    for i in range(total):
        drain = drain_last and i == total - 1
        metrics = {"started": 1, "completed": 1, "invalid": 0}
        if not drain:
            metrics["latency"] = p95
        if i % 100 == (i // 100) % len(slots):
            metrics["validated_full"] = 1
        for metric, value in metrics.items():
            tags = {"request": slots[i % len(slots)], "valid": "true",
                    "phase": "drain" if drain and metric != "started" else phase}
            yield json.dumps({"type": "Point", "metric": "feature_" + metric, "data": {"value": value, "tags": tags}})


class RotatingControls(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.runner = collector.load_runner()
        self.directory = Path(tmp) / "results" / "iteration"
        self.directory.mkdir(parents=True)
        self.plan = {
            "mode": "comparison", **MODES["comparison"], "record_invalid_windows": True,
            "calibration_design": evidence.BALANCED_DESIGN, "isolated_generator": {"present": True},
            "protocol": "ogc", "corpus_key": "v2", "servers": paired.SERVERS,
            "effective_compose": {s: {"services": {f"postgis-{s}": {"command": ["postgres"]}}}
                                  for s in paired.SERVERS},
            "corpus": json.loads((ROOT / "config/feature-corpus-v2.json").read_text()),
            "reuse_fixture": False, "compression": "identity", "number_matched_policy": "Exact",
            "validation_sample_rate": 100, "binding": "test",
            "scenarios": list(full_suite_plan.feature_job("ogc", "v2")["scenarios"]),
            "images": {"k6": {"reference": "k6", "id": "abc"}}, "generator_budget": {"cpus": 8},
            "host_identity": {"node": "sut"}, "order": paired.ORDER, "harness": {"content": "abc"},
        }
        self.probe = {"boot_id": "remote", "docker_cpus": 8, "k6_image_id": "abc"}
        self.remote = {"node": "client", "boot_id": "remote", "logical_cpus": 8}
        paired.write(self.directory / "campaign.json", self.plan)
        paired.write(self.directory / "generator-probe.json", self.probe)
        paired.write(self.directory / "attempts.json", [])

    def use_v1(self):
        self.plan.pop("record_invalid_windows")
        self.plan.update(corpus_key="v1", corpus=json.loads((ROOT / "config/feature-corpus-v1.json").read_text()),
                         scenarios=list(full_suite_plan.feature_job("ogc", "v1")["scenarios"]),
                         isolated_generator={"sut_host": "sut"})
        paired.write(self.directory / "campaign.json", self.plan)

    def preflight(self, folder, attempt):
        """Supply database replies but retain the runner's actual oracle and k6 input format."""
        runner = self.runner
        counts = full_suite.PLAN["feature"]["v2_table_rows"]
        v2 = self.plan["corpus_key"] == "v2"
        database = {"rows": 100000, "analyzed": True, "settings": {"work_mem": "4096"}}
        if v2:
            database.update(table_rows=counts, rows=sum(counts.values()))
            runner.write(folder / "post-load.json", {
                "statement": "VACUUM (ANALYZE) " + ", ".join("public." + t for t in sorted(counts)),
                "index": "CREATE INDEX idx_bench_parcels_category_id ON public.bench_parcels USING btree (category, id)",
                "ready": True, "vacuum_seconds": 1, "wait_seconds": 2, "workers": [0, 0, 0],
            })
        runner.write(folder / "database.json", database)
        runner.write(folder / "compose.json", self.plan["effective_compose"][attempt["server"]])
        attempt["database_fingerprint"] = fingerprint(database)
        corpus = self.plan["corpus"]

        def sql(query):
            if query.startswith("SELECT json_build_array(ST_X"):
                return [139.7, 35.6]
            return {"features": [{"id": 1}], "matched": 1}

        config = runner.oracle(corpus, sql)
        probe = dict(corpus, requests=[{"id": "ordering-desc", "order": "desc"}])
        config["preflight_requests"] = runner.oracle(probe, sql)["requests"]
        requests = config["requests"] + config["preflight_requests"]
        for request in requests:
            request["url"] = runner.request_url(attempt["server"], "ogc", request, "http://sut:8080", corpus=corpus)
        runner.write(folder / "oracle.json", config)
        if v2:
            runner.share_expected_values(folder, config)
        config.update(protocol="ogc", duration=1, drain=runner.DRAIN_SECONDS, phase="warmup", vus=1,
                      scenario=requests[0]["id"], validation_sample_rate=1, compression="identity",
                      require_exact_count=runner.requires_exact_count(self.plan))
        runner.write(folder / "preflight-input.json", config)
        checks = [{"id": r["id"], "returned": 1, "expected": 1, "countMetadata": "number",
                   "encoding": "identity"} for r in requests]
        attempt.update(rows={}, response_contract=checks)
        logged = [dict(c, failure=None) for c in checks]
        runner.write(folder / "preflight-preflight.json", logged)
        (folder / "preflight.log").write_text(json.dumps({"msg": "PREFLIGHT " + json.dumps(logged)}))
        config.update(duration=6, vus=10, validation_sample_rate=self.plan["validation_sample_rate"])
        return config

    def test_measurements_reconstruct_both_servers_preflights_in_every_pair(self):
        job = full_suite_plan.feature_job("ogc", "v2")
        self.plan["isolated_generator"]["sut_host"] = "sut"
        self.plan["calibration"] = {group: [] for group in paired.GROUPS}
        attempts = []
        for rep, servers in enumerate(paired.ORDER, 1):
            for server in servers:
                folder = self.directory / f"pair{rep}-{server}"
                folder.mkdir()
                attempt = {"id": folder.name, "server": server, "repetition": rep}
                self.preflight(folder, attempt)
                attempt["rows"] = {k: {"vus": v} for k, v in job["scenarios"].items()}
                attempt["artifact_sha256"] = {str(p.relative_to(self.directory)): paired.digest(p)
                                              for p in folder.iterdir()}
                attempts.append(attempt)
        report = {"publishable": True, "accounted": True, "publication_failures": []}
        paired.write(self.directory / "report.json", report)
        paired.write(self.directory / "generator-probe-after.json", self.probe)

        def verify():
            paired.write(self.directory / "attempts.json", attempts)
            with (patch.object(full_suite, "feature_plan", return_value=self.plan),
                  patch.object(full_suite, "check_query_runtime"), patch.object(full_suite, "check_query_streams"),
                  patch.object(full_suite, "check_query_logs"),
                  patch.object(paired, "verify_calibrations"), patch.object(paired, "verify_attempts"),
                  patch.object(evidence, "report", return_value=report)):
                return full_suite.feature(self.directory, {job["id"]: job})

        with patch.object(full_suite, "check_v2_ogc_preflight", wraps=full_suite.check_v2_ogc_preflight) as audit:
            self.assertEqual(verify(), job["id"])
            self.assertEqual([call.args[2]["id"] for call in audit.call_args_list], [a["id"] for a in attempts])
        # A matching digest and successfully replayed timing report cannot establish
        # that the last fixture's baseline was itself the scheduled workload.
        target = attempts[-1]
        name = f"{target['id']}/preflight-input.json"
        path = self.directory / name
        original = paired.read(path)
        first = original["requests"][0]
        for change, message in [
            ({"url": first["url"] + "&extra=1"}, "preflight URL"),
            ({"url": first["url"].replace("sut:8080", "wrong:8080")}, "measurement endpoint"),
            ({"expected_index": 1}, "oracle index"),
            ({"expected_count": 2}, "oracle count"),
        ]:
            with self.subTest(change=change):
                paired.write(path, {**original, "requests": [first | change, *original["requests"][1:]]})
                target["artifact_sha256"][name] = paired.digest(path)
                with self.assertRaisesRegex(ValueError, message):
                    verify()
        paired.write(path, original)
        target["artifact_sha256"][name] = paired.digest(path)
        name = f"{target['id']}/oracle-values.json"
        path = self.directory / name
        values = paired.read(path)
        values[0]["features"][0]["id"] += 1
        paired.write(path, values)
        target["artifact_sha256"][name] = paired.digest(path)
        with self.assertRaisesRegex(ValueError, "database oracle"):
            verify()
        # Rewriting the source as well gives one self-consistent fixture with
        # the wrong ordered result, even though the page length is unchanged.
        name = f"{target['id']}/oracle.json"
        path = self.directory / name
        oracle = paired.read(path)
        oracle["requests"][0]["expected"] = values[0]
        paired.write(path, oracle)
        target["artifact_sha256"][name] = paired.digest(path)
        with self.assertRaisesRegex(ValueError, "ordered database answers differ"):
            verify()

    def collect(self, geo_p95=105, change_input=None, bad_transfer=False):
        def emit(path, config, name, isolated):
            self.assertEqual("-isolated-" in name, isolated)
            data = dict(config)
            if change_input is not None:
                change_input(name, data)
            paired.write(path / (name + "-input.json"), data)
            paired.write(path / (name + "-preflight.json"), paired.read(path / "preflight-preflight.json"))
            (path / (name + ".log")).write_text((path / "preflight.log").read_text())
            raw = path / (name + ".jsonl")
            latency = geo_p95 if "geoserver" in path.name and "observer_off" in name else 100
            points = stream(self.plan["corpus"]["mixed"], 10, config["phase"], latency)
            raw.write_text("\n".join([json.dumps({"file": str(raw)}), *points]))
            if isolated:
                digest = "unexpected" if bad_transfer and name.endswith("-warmup") else paired.digest(raw)
                paired.write(path / (name + "-status.json"), {"k6_status": 0, "points_sha256": digest})
            return raw, []

        def execute(directory, plan, attempt, save, calibration_workload):
            folder = directory / attempt["id"]
            folder.mkdir()
            paired.write(folder / "plugins.json", plugin_receipt())
            if attempt["server"] == "geoserver":
                seal_logging(directory, attempt)
            config = self.preflight(folder, attempt)
            calibration_workload(folder, {"k6": "x"}, "db", config, attempt, save)
            hashes = {str(p.relative_to(directory)): paired.digest(p) for p in folder.iterdir()}
            attempt.update(status="passed", cleaned=True, artifact_sha256=hashes)
            save()

        runner = SimpleNamespace(
            ROOT=self.directory.parents[1], write=paired.write, source_fingerprint=lambda: "abc",
            host_identity=lambda: self.plan["host_identity"], verify_snapshot=Mock(), execute_attempt=execute,
            run_k6=lambda ids, path, config, name: emit(path, config, name, False),
            run_remote_k6=lambda host, image, budget, tests, path, config, name, *, verify_transfer:
                emit(path, config, name, verify_transfer),
        )
        args = ["observer", "--campaign", str(self.directory), "--scenarios", "mixed:vus:10"]
        with (patch.object(collector, "Observer") as observer,
              patch.object(collector, "load_runner", return_value=runner),
              patch.object(collector, "remote_host_identity", return_value=self.remote),
              patch.object(sys, "argv", args), contextlib.redirect_stdout(io.StringIO()) as output):
            observer.return_value.summary.return_value = {
                "samples": 1, "failures": [],
                "max_database_pressure": {"source_sessions": 1, "source_active": 1, "parallel_workers": 0},
            }
            self.assertEqual(collector.main(), 0)
            self.assertEqual(observer.call_count, 6)
        expected = "rejected (variation exceeds 5%)" if geo_p95 > 105 else "awaiting raw replay"
        self.assertIn(f"Calibration {expected}.", output.getvalue())
        self.assertEqual(len(list(self.directory.glob("*/*.jsonl"))), 36)

    def test_equal_to_gate_is_accepted_and_archive_replays_after_move(self):
        self.check_archive_replay()

    def test_v1_rotates_on_six_fixtures_and_replays_inline_oracles_after_move(self):
        self.use_v1()
        self.assertTrue(paired.require_design(self.plan))
        self.assertFalse(evidence.record_invalid_windows(self.plan))
        self.check_archive_replay()

    def check_archive_replay(self):
        self.collect()
        summary = paired.verify_balanced(self.directory, self.plan, self.probe)
        paired.write(self.directory / "both-calibrations.json", {"binding": "test", "receipts": summary})
        self.plan["calibration"] = paired.read(self.directory / "calibration-honua.json")
        (self.directory / "calibration").mkdir()
        for group in paired.GROUPS:
            for i, row in enumerate(self.plan["calibration"][group]):
                target = self.directory / "calibration" / f"{group}-{i}-{row['sha256']}.jsonl"
                target.write_bytes((self.directory / row["raw_points"]).read_bytes())
                row["raw_points"] = str(target)
        archive = self.directory.parents[1] / "archive" / self.directory.name
        archive.parent.mkdir()
        self.directory.rename(archive)
        for raw in archive.glob("*/*.jsonl"):
            raw.with_suffix(".jsonl.gz").write_bytes(gzip.compress(raw.read_bytes()))
            raw.unlink()
        paired.verify_calibrations(archive, self.plan)
        self.runner.gate_comparison(archive, self.plan)
        with (patch.dict(self.plan["calibration"], server="geoserver"),
              self.assertRaisesRegex(ValueError, "Embedded calibration")):
            paired.verify_calibrations(archive, self.plan)
        with self.assertRaisesRegex(ValueError, "host mismatch"):
            paired.verify_balanced(archive, self.plan, dict(self.probe, boot_id="changed"))
        report = next(archive.glob("observer-*-report.json"))
        data = paired.read(report)
        data["attempts"][2]["observer_order"] = data["attempts"][0]["observer_order"]
        paired.write(report, data)
        paired.write(next(archive.glob("observer-*-attempts.json")), data["attempts"])
        with self.assertRaisesRegex(ValueError, "treatment order"):
            self.runner.gate_comparison(archive, self.plan)

    def test_v1_rejects_rehashed_inline_page_or_inconsistent_control_log(self):
        self.use_v1()
        self.collect()
        path = next(self.directory.glob("observer-*-report.json"))
        data = paired.read(path)
        attempt = data["attempts"][-1]
        folder = self.directory / attempt["id"]
        target = folder / "oracle.json"
        original = paired.read(target)
        for mode, error in (("oracle", "inline database oracle"), ("log", "preflight receipt")):
            with self.subTest(mode=mode):
                if mode == "oracle":
                    changed = paired.read(target)
                    changed["requests"][0]["expected"]["features"][0]["id"] += 1
                    paired.write(target, changed)
                else:
                    paired.write(target, original)
                    target = next(folder.glob("*-isolated-measurement.log"))
                    target.write_text(json.dumps({"msg": "PREFLIGHT []"}))
                for artifact in (target, folder / "oracle.json"):
                    attempt["artifact_sha256"][str(artifact.relative_to(self.directory))] = paired.digest(artifact)
                paired.write(path, data)
                paired.write(next(self.directory.glob("observer-*-attempts.json")), data["attempts"])
                with self.assertRaisesRegex(ValueError, error):
                    paired.verify_balanced(self.directory, self.plan, self.probe)

    def test_v1_rejected_calibration_retains_both_receipts_and_no_measurements(self):
        self.use_v1()
        self.collect(geo_p95=105.001)
        with self.assertRaisesRegex(ValueError, "geoserver.*observer_off p95") as ctx:
            paired.verify_balanced(self.directory, self.plan, self.probe)
        paired.write(self.directory / "runner-status.json",
                     {"step": "verify-calibration", "status": "failed", "reason": f"ValueError: {ctx.exception}"})
        with patch.object(full_suite, "feature_plan", return_value=self.plan):
            summary = review.review_attempt(self.directory)
        self.assertFalse(summary["passed"])
        self.assertEqual(set(summary["servers"]), set(paired.SERVERS))

    def test_excessive_variation_on_either_server_rejects_and_retains_both_receipts(self):
        self.collect(geo_p95=105.001)
        with self.assertRaisesRegex(ValueError, "geoserver.*observer_off p95") as ctx:
            paired.verify_balanced(self.directory, self.plan, self.probe)
        _, _, failures = review.review_balanced(self.directory, self.plan, self.probe)
        status = {"step": "verify-calibration", "status": "failed", "reason": f"ValueError: {ctx.exception}"}
        review._terminal(self.directory, status, "verify-calibration", failures)

    def test_control_input_with_wrong_phase_rejected_even_with_matching_hash(self):
        def change(name, data):
            if name.endswith("observer_on-measurement"):
                data["phase"] = "warmup"

        self.collect(change_input=change)
        with self.assertRaisesRegex(ValueError, "Control input or preflight changed"):
            paired.verify_balanced(self.directory, self.plan, self.probe)

    def test_partial_transfer_rejected(self):
        self.collect(bad_transfer=True)
        with self.assertRaisesRegex(ValueError, "transfer"):
            paired.verify_balanced(self.directory, self.plan, self.probe)

    def test_design_downgrade_rejected(self):
        self.assertTrue(paired.require_design(self.plan))
        self.plan.pop("calibration_design")
        with self.assertRaisesRegex(ValueError, "within-fixture"):
            paired.require_design(self.plan)
        with self.assertRaisesRegex(ValueError, "within-fixture"):
            paired.require_design(self.plan, allow_legacy_v1=True)

    def test_v1_rotation_requires_complete_comparison_and_replay_alone_accepts_legacy_design(self):
        self.use_v1()
        for changes in ({"scenarios": self.plan["scenarios"][:-1]}, {"reuse_fixture": True},
                        {"record_invalid_windows": True}, {"protocol": "gsr"}, {"mode": "diagnostic"},
                        {"isolated_generator": None}, {"calibration_design": "unknown"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                paired.require_design(self.plan | changes, allow_legacy_v1=True)
        self.plan.pop("calibration_design")
        with self.assertRaisesRegex(ValueError, "within-fixture"):
            paired.require_design(self.plan)
        self.assertFalse(paired.require_design(self.plan, allow_legacy_v1=True))

    def test_k6_sampler_replays_weighted_and_single_requests(self):
        # Execute the actual k6 loop and feed its metric tags to the offline verifier.
        script = r"""
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const source = fs.readFileSync('src/tests/feature-campaign.js', 'utf8')
 .replace(/^import .*;$/gm, '').replace('export default function (data)', 'function iterate(data)')
 .replaceAll('export function ', 'function ').replaceAll('export const ', 'const ')
 + fs.readFileSync('src/tests/explicit-errors.js', 'utf8').replaceAll('export function ', 'function ');
const config = JSON.parse(fs.readFileSync(0, 'utf8'));
const exec = {scenario: {progress: 0, iterationInTest: 0}};
const selected = [];
const answer = '{"type":"FeatureCollection","features":[]}';
const validated = Object.fromEntries(config.requests.map(r=>[r.id,{bytes:answer.length,start:'{"type":"FeatureCollection"'}]));
class Metric {
  constructor(name) {this.name = name;}
  add(value, tags) {
    console.log(JSON.stringify({type:'Point',metric:this.name,data:{value,tags}}));
  }
}
const context = {exec, __ENV:{CAMPAIGN_INPUT:'input'}, open:()=>JSON.stringify(config),
  Counter:Metric, Trend:Metric, validateFeatureResponse:()=>null, Uint8Array, console,
  http:{get:(_url, opts)=>{
    if (opts.responseType === 'text') selected.push(exec.scenario.iterationInTest);
    exec.scenario.progress += 0.0001;
    return {status:200,headers:{'Content-Type':'application/json'},body:answer,json:()=>({})};
  }}};
vm.runInNewContext(source + ';this.iterate=iterate;', context);
for (let i = 0; i < 1102; i++) {
  exec.scenario.iterationInTest = i;
  context.iterate({validated});
}
const mixed = config.scenario === 'mixed';
const offset = config.mixed_validation_offset || 0;
assert.deepEqual(selected, Array.from({length:12}, (_, i)=>100 * i + (mixed ? (i + offset) % 10 : 0))
  .filter(i => i < 1102));
"""
        raw = self.directory / "k6.jsonl"
        for scenario, offset in [("parcel-equality", None), ("mixed", None), *(("mixed", n) for n in range(0, 10, 2))]:
            config = dict(self.plan["corpus"], scenario=scenario, validation_sample_rate=100, phase="measurement",
                          protocol="ogc", duration=120, vus=10)
            if offset is not None:
                config["mixed_validation_offset"] = offset
            with raw.open("w") as points:
                subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                               check=True, text=True, input=json.dumps(config), stdout=points)
            slots = config["mixed"] if scenario == "mixed" else [scenario]
            result = feature_samples.summarize(raw, 120, window_requests=set(slots), validation_slots=slots,
                                        validation_offset=offset)
            self.assertEqual(result["failures"], [])
            self.assertEqual(result["counts"]["validated_full"], 11 if offset else 12)
            if offset is not None:
                self.assertEqual(set(result["full_validation_counts"]), set(slots))
            else:
                self.assertNotIn("full_validation_counts", result)
            if offset:
                with self.assertRaisesRegex(ValueError, "sample differs"):
                    feature_samples.summarize(raw, 120, window_requests=set(slots), validation_slots=slots)

    def test_full_validation_includes_draining_requests(self):
        slots = self.plan["corpus"]["mixed"]
        points = list(stream(slots, 203, "measurement", 100, drain_last=True))
        raw = self.directory / "raw.jsonl"
        raw.write_text("\n".join(points))
        summary = feature_samples.summarize(raw, 120, window_requests=set(slots), validation_slots=slots)
        self.assertEqual(summary["counts"]["validated_full"], 2)
        raw.write_text("\n".join(points[:-1]))
        with self.assertRaisesRegex(ValueError, "sample differs"):
            feature_samples.summarize(raw, 120, window_requests=set(slots), validation_slots=slots)
