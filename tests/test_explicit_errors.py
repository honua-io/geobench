"""The k6 scripts must separate explicit errors from wrong answers."""

import json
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
const context = {Rate: Metric, Trend: Metric};
vm.runInNewContext(source, context);
"""

EXPLICIT = {
    "refused": [503, 0, "busy"],
    "redirect": [302, 0, ""],
    "timeout": [0, 1050, None],
    "transfer failed after the status line": [200, 1000, '{"type":'],
    "WMS exception": [200, 0, '\ufeff<?xml version="1.0"?>\n<!-- x -->\n<!DOCTYPE ServiceExceptionReport SYSTEM "a.dtd">\n'
                               '<ServiceExceptionReport version="1.3.0"><ServiceException/></ServiceExceptionReport>'],
    "OWS exception": [200, 0, '<ows:ExceptionReport xmlns:ows="x"/>'],
    "GeoServices error": [200, 0, '{"error":{"code":500,"message":"busy"}}'],
    "OGC API exception": [200, 0, '{"code":"NoApplicableCode","description":"busy"}'],
    "problem details": [200, 0, '{"title":"Busy","status":503}'],
}
WRONG = {
    "wrong count": [200, 0, '{"type":"FeatureCollection","features":[]}'],
    "features with an error member": [200, 0, '{"type":"FeatureCollection","features":[],"error":{"code":1}}'],
    "malformed": [200, 0, '{"features":'],
    "empty": [200, 0, ""],
    "missing body": [200, 0, None],
    "HTML page": [200, 0, "<html><body>ServiceExceptionReport</body></html>"],
    "another XML document": [200, 0, "<ServiceExceptionReporter/>"],
    "null error": [200, 0, '{"error":null}'],
}


def run_node(script, value):
    subprocess.run(["node", "--input-type=module", "-e", HARNESS + script], input=json.dumps(value),
                   text=True, cwd=ROOT, check=True)


class ExplicitErrorTests(unittest.TestCase):
    def test_classes_for_text_and_binary_bodies(self):
        run_node(r"""
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
for (const [expected, group] of [[true, cases.explicit], [false, cases.wrong]]) {
  for (const [name, [status, error_code, text]] of Object.entries(group)) {
    const binary = text === null ? null : Uint8Array.from(Buffer.from(text)).buffer;
    for (const body of [text, binary]) {
      assert.equal(context.isExplicitError({status, error_code, body}), expected, name);
    }
  }
}
assert.equal(context.isExplicitError({status: 200, body: '<ServiceException>' + 'x'.repeat(70000)}), false);
""", {"explicit": EXPLICIT, "wrong": WRONG})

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


if __name__ == "__main__":
    unittest.main()
