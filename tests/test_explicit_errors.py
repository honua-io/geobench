"""The k6 scripts must separate explicit errors from wrong answers."""

import json
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r"""
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const source = ['explicit-errors', 'response-outcome'].map(name => fs.readFileSync('src/tests/' + name + '.js', 'utf8')
  .replace(/^import .*;$/gm, '').replaceAll('export function ', 'function ')).join('\n');
const samples = {};
function Metric(name) { this.add = value => { (samples[name] ??= []).push(value); }; }
const context = {Counter: Metric, Rate: Metric, Trend: Metric, Uint8Array};
vm.runInNewContext(source, context);
"""

TRANSPORT = {
    "refused": [503, 0, "busy"],
    "redirect": [302, 0, ""],
    "timeout": [0, 1050, None],
    "transfer failed after the status line": [0, 1000, '{"type":'],
    "refused with a body that is not a report": [500, 0, "<html/>"],
}
REPORTS = {
    "WMS 1.1.1 ServiceExceptionReport": '\ufeff<?xml version="1.0"?>\n<!-- x -->\n<!DOCTYPE ServiceExceptionReport SYSTEM "a.dtd">\n'
                                        "<ServiceExceptionReport><ServiceException/></ServiceExceptionReport>",
    "WMS 1.3.0 ServiceExceptionReport": '<ogc:ServiceExceptionReport xmlns:ogc="x" version="1.3.0"><ogc:ServiceException code="a"/>'
                                        "</ogc:ServiceExceptionReport>\n",
    "OWS ExceptionReport": '<ows:ExceptionReport xmlns:ows="x"><ows:Exception exceptionCode="NoApplicableCode"/></ows:ExceptionReport>',
    "OWS ExceptionReport in JSON": '{"version":"2.0.0","exceptions":[{"code":"NoApplicableCode","text":"busy"}]}',
    "GeoServices error": '{"error":{"code":500,"message":"busy","details":[]}}',
    "GeoServices error without a code": '{"error":{"message":"busy"}}',
    "OGC API exception": '{"code":"NoApplicableCode","description":"busy"}',
    "OGC API exception with its only required member": '{"code":"NoApplicableCode"}',
    "OGC API exception with a numeric code": '{"code":503,"description":"busy"}',
    "problem document": '{"type":"about:blank","title":"Busy","status":503,"detail":"later","instance":"/a"}',
    "problem document without a status": '{"title":"Busy"}',
    "problem document with only a detail": '{"detail":"later"}',
}
ANSWERS = {
    "wrong count": '{"type":"FeatureCollection","features":[]}',
    "features with an error": '{"type":"FeatureCollection","features":[],"error":{"code":1}}',
    "count beside an error": '{"error":{"code":1,"message":"busy"},"count":17}',
    "IDs beside an error": '{"error":{},"objectIds":[1,2]}',
    "total beside an exception": '{"code":"a","description":"b","numberMatched":5}',
    "features beside a problem": '{"title":"Busy","status":503,"features":[]}',
    "problem that reports success": '{"title":"Fine","status":200}',
    "collection after an XML report": "<ExceptionReport><Exception/></ExceptionReport><wfs:FeatureCollection/>",
    "XML report inside an answer": "<FeatureCollection><ExceptionReport></ExceptionReport></FeatureCollection>",
    "XML report that is cut off": "<ExceptionReport><Exception/>",
    "malformed": '{"features":',
    "empty": "",
    "missing body": None,
    "empty object": "{}",
    "HTML page": "<html><body>ServiceExceptionReport</body></html>",
    "another XML document": "<ServiceExceptionReporter></ServiceExceptionReporter>",
    "empty error": '{"error":{}}',
    "null error": '{"error":null}',
}


def run_node(script, value):
    subprocess.run(["node", "--input-type=module", "-e", HARNESS + script], input=json.dumps(value),
                   text=True, cwd=ROOT, check=True)


class ExplicitErrorTests(unittest.TestCase):
    def test_classes_for_text_and_binary_bodies(self):
        run_node(r"""
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const bodies = text => [text, text === null ? null : Uint8Array.from(Buffer.from(text)).buffer];
for (const [name, [status, error_code, text]] of Object.entries(cases.transport)) {
  for (const body of bodies(text)) assert.equal(context.isExplicitError({status, error_code, body}), true, name);
}
for (const [expected, group] of [[true, cases.reports], [false, cases.answers]]) {
  for (const [name, text] of Object.entries(group)) {
    for (const body of bodies(text)) {
      assert.equal(context.isExplicitError({status: 200, error_code: 0, body}), expected, name);
      if (expected) assert.equal(context.startsLikeExceptionReport(body), true, name);
    }
  }
}
const long = '<ExceptionReport>' + 'x'.repeat(70000) + '</ExceptionReport>';
assert.equal(context.isExplicitError({status: 200, body: long}), false);
""", {"transport": TRANSPORT, "reports": REPORTS, "answers": ANSWERS})

    def test_a_body_that_cannot_be_decompressed_is_a_wrong_answer(self):
        run_node("assert.equal(context.isExplicitError({status: 0, error_code: 1701, body: null}), false);", {})

    def test_the_start_of_a_normal_answer_is_not_mistaken_for_a_report(self):
        run_node(r"""
for (const text of ['{"type":"FeatureCollection","features":[]}', '{ "type" : "FeatureCollection"}',
    '{"displayFieldName":"","features":[]}', '{"objectIdFieldName":"id"}']) {
  assert.equal(context.startsLikeExceptionReport(text), false, text);
}
""", {})

    def test_an_unsampled_exception_document_is_an_explicit_error(self):
        run_node(r"""
const sources = ['explicit-errors', 'feature-campaign'].map(name => fs.readFileSync('src/tests/' + name + '.js', 'utf8').replace(/^import .*;$/gm, '')
  .replace('export default function ()', 'function iterate()').replaceAll(/export (function|const) /g, '$1 '));
const config = {scenario: 'equality', requests: [{id: 'equality', url: 'http://test', expected: {features: []}}],
  fields: [], protocol: 'ogc', duration: 1, phase: 'measurement', vus: 1};
const page = {status: 200, headers: {'Content-Type': 'application/json'}, timings: {duration: 1}};
const loop = {Counter: Metric, Trend: Metric, Uint8Array, open: () => JSON.stringify(config), __ENV: {CAMPAIGN_INPUT: 'input'}, console: {error() {}},
  exec: {scenario: {progress: 0.5, iterationInTest: 1}}, http: {get: () => page}};
vm.runInNewContext(sources.join('\n'), loop);
for (const [text, explicit, wrong] of [
  ['{"type":"FeatureCollection","features":[]}', [0], undefined],
  ['{"code":"NoApplicableCode","description":"busy"}', [1], undefined],
  ['{"error":{"code":500,"message":"busy"}}', [1], undefined],
  ['{"error":{"code":500,"message":"busy"},"count":17}', [0], [1]],
]) {
  Object.keys(samples).forEach(name => delete samples[name]);
  page.body = Uint8Array.from(Buffer.from(text)).buffer;
  loop.iterate({bytes: {equality: 10}});
  assert.equal(samples.feature_validated_full, undefined);
  assert.deepEqual([samples.feature_explicit_error, samples.feature_wrong_answer], [explicit, wrong], text);
}
""", {})

    def test_a_request_is_counted_when_it_starts_and_times_out_before_the_drain_ends(self):
        run_node(r"""
const plain = value => JSON.parse(JSON.stringify(value));
assert.deepEqual(plain(context.startRequest({redirects: 0})), {timeout: '25s', redirects: 0});
assert.equal(context.startRequest({timeout: '50s'}).timeout, '50s');
assert.deepEqual(samples.requests_started, [1, 1]);
const drain = fs.readFileSync('src/tests/duration-helpers.js', 'utf8').match(/drainSeconds = (\d+)/);
assert.ok(25 < Number(drain[1]));
""", {})

    def test_each_outcome_is_counted_once_and_only_success_has_latency(self):
        run_node(r"""
const response = (status, duration) => ({status, body: '{}', timings: {duration}});
context.recordOutcome(response(200, 5), true);
context.recordOutcome(response(503, 1), false);
context.recordOutcome(response(200, 2), false);
assert.deepEqual(samples, {errors: [false, true, true], explicit_errors: [false, true, false],
  wrong_answers: [false, false, true], successful_duration: [5]});
const limits = context.outcomeThresholds(['bbox_size:small']);
const gates = Object.entries(limits).filter(([, [limit]]) => !limit.endsWith('>=0')).map(([name]) => name);
assert.deepEqual(gates, ['wrong_answers', 'wrong_answers{bbox_size:small}']);
""", {})

    def test_every_track_counts_outcomes_and_ships_the_classifier_to_a_remote_generator(self):
        remote = "\n".join((ROOT / "scripts" / name).read_text() for name in
                           ("benchmark_remote_k6.py", "raster_remote_k6.py"))
        for module in ("explicit-errors", "response-outcome"):
            self.assertEqual(remote.count(f'"{module}"'), 2)
        for path in (ROOT / "src/tests").glob("*.js"):
            source = path.read_text()
            if "export var options" in source or "export const options" in source:
                with self.subTest(track=path.name):
                    self.assertIn("isExplicitError(" if "campaign" in path.name else "recordOutcome(", source)
                    self.assertNotIn('new Rate("errors")', source)
                    if "campaign" not in path.name:
                        sent = re.findall(r"= http\.(?:get|post|put|del)\(", source)
                        preflights = source.count("expectedStatuses(")
                        self.assertEqual(len(sent) - preflights, source.count("startRequest({"))


if __name__ == "__main__":
    unittest.main()
