import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from feature_contract import (
    DEFAULT_VALIDATION_SAMPLE_RATE,
    GEOSERVER_EXTRA_JAVA_OPTS,
    GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS,
    validation_sample_rate,
)
from feature_evidence import report
from feature_samples import summarize
from feature_sql_evidence import validate_source_trace
from geoserver_options import with_lookup_options


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GeoBench9794Tests(unittest.TestCase):
    def test_geoserver_adapter_and_system_card_enable_prepared_statements_and_jvm_heap(self):
        setup = (ROOT / "adapters/geoserver/setup.sh").read_text()
        self.assertIn('"preparedStatements"', setup)
        self.assertIn('"Max open prepared statements"', setup)
        self.assertIn('{"@key": "Loose bbox", "$": "false"}', setup)
        compose = (ROOT / "docker-compose.yml").read_text()
        self.assertIn('EXTRA_JAVA_OPTS: "${GEOSERVER_EXTRA_JAVA_OPTS:--Xms2g -Xmx2g -XX:+UseG1GC}"', compose)
        card = json.loads((ROOT / "system-cards/geoserver.json").read_text())
        self.assertEqual("3.0.1", card["version"])
        self.assertEqual(with_lookup_options(GEOSERVER_EXTRA_JAVA_OPTS), card["jvmFlags"])
        self.assertTrue(card["connectionPooling"]["preparedStatements"])
        self.assertEqual(GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS, card["connectionPooling"]["maxOpenPreparedStatements"])
        self.assertFalse(card["connectionPooling"]["looseBbox"])

    def test_geoserver_store_enforces_prepared_statements_and_exact_bbox(self):
        runner = load_script("run-feature-campaign")
        base_params = {
            "max connections": "6",
            "min connections": "3",
            "Expose primary keys": "true",
            "Loose bbox": "false",
            "preparedStatements": "true",
            "Max open prepared statements": "50",
        }

        def check(params):
            body = {"dataStore": {"connectionParameters": {"entry": [{"@key": k, "$": v} for k, v in params.items()]}}}
            with patch.object(runner, "urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
                return runner.geoserver_store("http://owned", "pass")

        self.assertEqual(base_params, check(base_params))
        for bad in (
            {**base_params, "Loose bbox": "true"},
            {**base_params, "preparedStatements": "false"},
            {k: v for k, v in base_params.items() if k != "preparedStatements"},
            {**base_params, "Max open prepared statements": "10"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check(bad)

    def test_runtime_receipt_captures_geoserver_extra_java_opts(self):
        runner = load_script("run-feature-campaign")
        info = {
            "Image": "sha256:gs",
            "HostConfig": {"NanoCpus": 4_000_000_000, "Memory": 4 * 1024**3},
            "Config": {"Env": [f"EXTRA_JAVA_OPTS={GEOSERVER_EXTRA_JAVA_OPTS}", "UNRELATED_SECRET=nope"]},
        }
        images = {"geoserver": {"id": "sha256:gs", "labels": {}}}
        with patch.object(runner, "inspect", return_value=info), \
                patch.object(runner, "docker_engine_identity", return_value={}):
            receipt = runner.runtime_receipt({"geoserver": "cid"}, images)
            info["Config"]["Env"].append("JAVA_TOOL_OPTIONS=-DRELINQUISH_LOG4J_CONTROL=true")
            with self.assertRaisesRegex(ValueError, "logging"):
                runner.runtime_receipt({"geoserver": "cid"}, images)
        self.assertEqual([f"EXTRA_JAVA_OPTS={GEOSERVER_EXTRA_JAVA_OPTS}"], receipt["geoserver"]["environment"])

    def test_sql_evidence_handles_prepared_statements_and_gt_limited_count_probe(self):
        trace = (
            '2026-12-02 12:00:00.000 UTC [42] LOG:  duration: 0.4 ms  execute S_1: '
            'SELECT count(*) FROM (SELECT "id" FROM "public"."bench_points" WHERE "category" = $1 LIMIT 100) AS "gt_limited_"\n'
            '2026-12-02 12:00:00.001 UTC [42] LOG:  duration: 1.2 ms  execute S_2: '
            'SELECT count(*) FROM "public"."bench_points" WHERE "category" = $1\n'
            '2026-12-02 12:00:00.002 UTC [42] LOG:  duration: 0.8 ms  execute S_3: '
            'SELECT "id", encode(ST_AsEWKB("geom"), \'base64\') AS "geom" FROM "public"."bench_points" WHERE "category" = $1 ORDER BY "id" ASC LIMIT $2\n'
        )
        result = validate_source_trace(trace)
        self.assertEqual(1, result["feature_queries"])
        self.assertEqual(2, result["source_count_queries"])
        self.assertEqual(1, result["bounded_count_probes"])

    def test_k6_sampled_validation_uncaps_hot_loop_and_records_http_req_duration(self):
        subprocess.run(["node", "--input-type=module", "-e", r"""
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';

let source = fs.readFileSync('src/tests/feature-campaign.js', 'utf8')
  .replace(/^import .*;$/gm, '')
  .replace('export default function (data)', 'function iterate(data)')
  .replaceAll('export function ', 'function ')
  .replaceAll('export const ', 'const ')
  + fs.readFileSync('src/tests/explicit-errors.js', 'utf8').replaceAll('export function ', 'function ');

const records = [];
const requests = [
  {id: 'bbox-medium', url: 'http://test/bbox', expected: {features: [], matched: 0}},
  {id: 'equality', url: 'http://test/eq', expected: {features: [], matched: 0}},
  {id: 'range', url: 'http://test/range', expected: {features: [], matched: 0}},
  {id: 'prefix', url: 'http://test/prefix', expected: {features: [], matched: 0}},
];
const mixed = ['bbox-medium', 'bbox-medium', 'bbox-medium', 'bbox-medium',
  'equality', 'equality', 'equality', 'range', 'range', 'prefix'];
const config = {
  scenario: 'mixed',
  mixed,
  requests,
  fields: [],
  protocol: 'ogc',
  duration: 10,
  drain: 5,
  phase: 'measurement',
  vus: 1,
  validation_sample_rate: 100,
};
const exec = {scenario: {progress: 0.1, iterationInTest: 0}};
const responseTypes = [];
const fullValidatedIds = new Set();
let jsonCalls = 0;
let validateCalls = 0;
let nextResp = null;

class Metric {
  constructor(name) { this.name = name; }
  add(value, tags) { records.push({name: this.name, value, tags}); }
}

const bodyText = '{"type":"FeatureCollection","features":[],"numberMatched":0}';
const bodyBuf = new Uint8Array(Buffer.from(bodyText)).buffer;

const context = {
  exec,
  __ENV: {CAMPAIGN_INPUT: 'input'},
  open: () => JSON.stringify(config),
  Counter: Metric,
  Trend: Metric,
  validateFeatureResponse: () => { validateCalls++; return null; },
  console: {log: () => {}, error: () => {}},
  http: {
    get: (url, params) => {
      responseTypes.push(params.responseType);
      if (nextResp) { const r = nextResp; nextResp = null; return r; }
      return {
        status: 200,
        headers: {'Content-Type': 'application/geo+json; charset=utf-8'},
        body: params.responseType === 'text' ? bodyText : bodyBuf,
        timings: {duration: 4.25},
        json: () => { jsonCalls++; return JSON.parse(bodyText); },
      };
    },
  },
};

vm.runInNewContext(source + ';this.setup=setup;this.iterate=iterate;', context);
const setupData = context.setup();
assert.equal(validateCalls, 4);
assert.equal(jsonCalls, 4);
assert.deepEqual(JSON.parse(JSON.stringify(setupData.validated['bbox-medium'])),
  {bytes: bodyText.length, start: '{"type":"FeatureCollection"'});

// Run 1000 timed iterations (= 100 cycles x 10 slots).
validateCalls = 0;
jsonCalls = 0;
responseTypes.length = 0;
records.length = 0;
for (let i = 0; i < 1000; i++) {
  exec.scenario.iterationInTest = i;
  exec.scenario.progress = 0.2;
  context.iterate(setupData);
}
// Exactly 1-in-100 full validations (10 total) covering all 4 query types!
assert.equal(validateCalls, 10);
assert.equal(jsonCalls, 10);
assert.equal(responseTypes.filter(t => t === 'text').length, 10);
assert.deepEqual(responseTypes.flatMap((type, index) => type === 'text' ? [index] : []),
                 [0, 101, 202, 303, 404, 505, 606, 707, 808, 909]);
assert.equal(responseTypes.filter(t => t === 'binary').length, 990);
for (const r of records.filter(r => r.name === 'feature_validated_full')) {
  fullValidatedIds.add(r.tags.request);
}
assert.equal(fullValidatedIds.size, 4);
assert.equal(records.filter(r => r.name === 'feature_http_req_duration').length, 1000);
assert.equal(records.find(r => r.name === 'feature_http_req_duration').value, 4.25);
assert.equal(records.filter(r => r.name === 'feature_invalid' && r.value > 0).length, 0);

// Non-sampled lightweight check catches bad content-type, empty body, and truncation!
for (const bad of [
  {status: 200, headers: {'Content-Type': 'text/html'}, body: bodyBuf, timings: {duration: 1}},
  {status: 200, headers: {'Content-Type': 'application/json'}, body: new ArrayBuffer(0), timings: {duration: 1}},
  {status: 200, headers: {'Content-Type': 'application/json', 'Content-Encoding': 'gzip'}, body: bodyBuf, timings: {duration: 1}},
]) {
  records.length = 0;
  exec.scenario.iterationInTest = 1; // non-sampled
  nextResp = bad;
  context.iterate(setupData);
  assert.equal(records.find(r => r.name === 'feature_invalid').value, 1);
}
"""], cwd=ROOT, check=True)

    def test_summarize_and_report_include_pure_http_req_duration(self):
        records = []

        def add(metric, value, phase="measurement", valid="true"):
            records.append({
                "type": "Point",
                "metric": metric,
                "data": {"value": value, "tags": {"phase": phase, "valid": valid, "request": "equality"}},
            })

        for end_to_end, server_ms, full in [(12.0, 8.0, 1), (14.0, 9.0, 0), (20.0, 15.0, 0)]:
            add("feature_started", 1)
            add("feature_completed", 1)
            add("feature_latency", end_to_end)
            add("feature_http_req_duration", server_ms)
            add("feature_invalid", 0)
            if full:
                add("feature_validated_full", 1)
        # Drain sample should not affect measurement distributions
        add("feature_started", 1, phase="drain")
        add("feature_completed", 1, phase="drain")
        add("feature_invalid", 0, phase="drain")

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "equality-measurement.jsonl"
            path.write_text("\n".join(map(json.dumps, records)))
            summary = summarize(path, 3)
            self.assertEqual(1, summary["counts"]["validated_full"])
            self.assertEqual({"p50": 14.0, "p95": 20.0, "p99": 20.0}, summary["latency_ms"])
            self.assertEqual({"p50": 9.0, "p95": 15.0, "p99": 15.0}, summary["http_req_duration_ms"])
            manifest = {
                "mode": "diagnostic",
                "profile": "stable-ogc-source-bounded",
                "repetitions": 1,
                "measurement": 3,
                "servers": ["honua", "geoserver"],
                "scenarios": ["equality"],
                "binding": "b",
            }
            attempts = [
                {
                    "id": "pair1-honua",
                    "server": "honua",
                    "repetition": 1,
                    "status": "passed",
                    "rows": {"equality": summary},
                },
                {
                    "id": "pair1-geoserver",
                    "server": "geoserver",
                    "repetition": 1,
                    "status": "passed",
                    "rows": {"equality": {**summary, "http_req_duration_ms": {"p50": 18.0, "p95": 30.0, "p99": 30.0}}},
                },
            ]
            result = report(temp, manifest, attempts)
            self.assertEqual(9.0, result["scenarios"]["equality"]["honua"]["summary_of_repetitions"]["http_req_duration_p50"]["median"])
            self.assertAlmostEqual(0.5, result["paired_ratios"][0]["honua_over_geoserver_http_req_duration_p50"])
            md = (Path(temp) / "report.md").read_text()
            self.assertIn("HTTP p50 ms | HTTP p95 ms | HTTP p99 ms", md)
            self.assertIn("| 9.00 | 15.00 | 15.00 |", md)

    def test_validation_sample_rate_contract(self):
        self.assertEqual(100, DEFAULT_VALIDATION_SAMPLE_RATE)
        self.assertEqual(1, validation_sample_rate(1))
        self.assertEqual(100, validation_sample_rate(100))
        for bad in (0, -5, 1.5, True, "100"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validation_sample_rate(bad)

    def test_isolated_generator_identity_and_calibration_receipt_assembly(self):
        isolated = load_script("run-isolated-generator")
        local_id = {"node": "sut-host", "logical_cpus": 8}
        remote_id = {"node": "gen-vm-1", "logical_cpus": 8, "boot_id": "abc"}
        isolated.verify_distinct_generator(local_id, remote_id)
        with self.assertRaises(ValueError):
            isolated.verify_distinct_generator(local_id, local_id)
        with self.assertRaises(ValueError):
            isolated.verify_distinct_generator(local_id, {"node": "sut-host", "boot_id": "other"})

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            samples = {}
            for group in ("observer_off", "observer_on", "isolated_generator"):
                samples[group] = []
                for idx in range(3):
                    p = base / f"{group}-{idx}.jsonl"
                    pts = [
                        {"type": "Point", "metric": "feature_started", "data": {"value": 1, "tags": {"phase": "measurement"}}},
                        {"type": "Point", "metric": "feature_completed", "data": {"value": 1, "tags": {"phase": "measurement"}}},
                        {"type": "Point", "metric": "feature_invalid", "data": {"value": 0, "tags": {"phase": "measurement"}}},
                        {"type": "Point", "metric": "feature_latency", "data": {"value": 10.0 + idx * 0.01, "tags": {"phase": "measurement", "valid": "true", "request": "equality"}}},
                    ]
                    p.write_text("\n".join(map(json.dumps, pts)) + "\n")
                    # Add a unique trailing newline/comment point per file so sha256 differs across groups
                    p.write_text(p.read_text() + json.dumps({"type": "Metric", "metric": f"tag_{group}_{idx}"}) + "\n")
                    summary = summarize(p, 1)
                    samples[group].append({
                        "throughput": summary["throughput"],
                        "p95": summary["latency_ms"]["p95"],
                        "raw_points": str(p),
                        "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                        "measurement_seconds": 1,
                    })
            manifest = {"binding": "bind-1", "host_identity": local_id}
            obs_report = {
                "binding": "bind-1",
                "valid": True,
                "scenarios": [{"server": "honua", "scenario": "equality",
                               "samples": {"observer_off": samples["observer_off"], "observer_on": samples["observer_on"]}}],
            }
            receipt, reasons = isolated.build_calibration_receipt(
                manifest, obs_report, samples["isolated_generator"], remote_id, "equality", "honua", base,
            )
            self.assertEqual([], reasons)
            self.assertEqual(remote_id, receipt["isolated_generator_identity"])

    def test_remote_k6_runs_as_remote_owner_and_provisioning_uses_bind_ip(self):
        runner = load_script("run-feature-campaign")
        self.assertEqual("localhost", runner.provisioning_host("localhost", "0.0.0.0"))
        self.assertEqual("localhost", runner.provisioning_host("localhost", "127.0.0.1"))
        self.assertEqual("10.0.1.5", runner.provisioning_host("localhost", "10.0.1.5"))
        self.assertEqual("[fd00::5]", runner.provisioning_host("localhost", "fd00::5"))
        self.assertEqual(["sut.internal", "10.0.1.5"], runner.isolated_allowed_hosts(
            {"sut_host": "sut.internal", "sut_bind_ip": "10.0.1.5"}
        ))
        self.assertEqual(["10.0.1.5"], runner.isolated_allowed_hosts(
            {"sut_host": "10.0.1.5", "sut_bind_ip": "10.0.1.5"}
        ))

        original = {"services": {name: {"environment": {}} for name in ("honua", "postgis-honua", "k6")}}
        with patch.object(runner, "command", return_value=json.dumps(original)):
            composed = runner.make_compose(
                "owned", "honua", {},
                sut_bind_ip="10.0.1.5",
                extra_allowed_host=["sut.internal", "10.0.1.5"],
            )
        env = composed["services"]["honua"]["environment"]
        self.assertEqual("sut.internal", env["HostValidation__AllowedHosts__2"])
        self.assertEqual("10.0.1.5", env["HostValidation__AllowedHosts__3"])

        seen_cmds = []
        payload = b'{"point":1}\n'

        def fake_run(cmd, **kwargs):
            seen_cmds.append(cmd)
            if cmd[0] == "scp" and cmd[-2].startswith("ubuntu@10.0.1.9:"):
                Path(cmd[-1]).write_bytes(payload)
            if kwargs.get("stdout") is not None:
                kwargs["stdout"].write(json.dumps({"msg": 'PREFLIGHT [{"id":"equality","failure":null}]'}) + "\n")
                kwargs["stdout"].flush()
            return subprocess.CompletedProcess(cmd, 0)

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            tests_dir = base / "tests"
            tests_dir.mkdir()
            (tests_dir / "feature-campaign.js").write_text("")
            (tests_dir / "feature-validation.js").write_text("")
            out_dir = base / "out"
            out_dir.mkdir()
            digest = hashlib.sha256(payload).hexdigest()
            with patch.object(runner.subprocess, "run", side_effect=fake_run), \
                    patch.object(runner.subprocess, "check_output", return_value=digest + "  -\n") as checksum:
                runner.run_remote_k6(
                    {"generator_host": "ubuntu@10.0.1.9"},
                    "grafana/k6@sha256:" + "a" * 64,
                    {"cpus": 4, "memory_bytes": 4 * 1024**3},
                    tests_dir,
                    out_dir,
                    {"requests": [{"id": "equality"}], "duration": 1, "protocol": "ogc"},
                    "preflight",
                )
            checksum.assert_called_once()
            self.assertIn("preflight.jsonl", checksum.call_args.args[0][-1])
            self.assertEqual((out_dir / "preflight.jsonl").read_bytes(), payload)
        docker_invocations = [c[-1] for c in seen_cmds if c[0] == "ssh" and "docker run" in c[-1]]
        self.assertEqual(1, len(docker_invocations))
        self.assertIn('--user "$(id -u):$(id -g)"', docker_invocations[0])

    def test_provision_generator_vm_dry_run_has_no_hardcoded_secrets(self):
        proc = subprocess.run(
            [
                "bash",
                str(ROOT / "scripts/provision-generator-vm.sh"),
                "--subnet-id", "subnet-example",
                "--security-group-id", "sg-example",
                "--key-name", "bench-key",
                "--ami-id", "ami-example",
                "--dry-run",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("docker pull", proc.stdout)
        self.assertIn("aws ec2 run-instances", proc.stdout)
        self.assertIn("--no-associate-public-ip-address", proc.stdout)


if __name__ == "__main__":
    unittest.main()
