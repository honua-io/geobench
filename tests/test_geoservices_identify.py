"""Require a GeoServices Identify response even for a diagnostic timing."""

import subprocess
import unittest
from pathlib import Path


class IdentifyChecksTests(unittest.TestCase):
    def test_requires_results_array_on_both_servers(self):
        helpers = Path(__file__).resolve().parents[1] / "src/tests/geoservices-helpers.js"
        script = helpers.read_text().replace('import { randomBbox } from "./helpers.js";', "const __ENV = {};")
        script += """
import assert from "node:assert/strict";
for (const server of ["honua", "geoserver"]) {
  __ENV.SERVER = server;
  const request = buildGeoservicesIdentifyRequest({geometry:"1,2", mapExtent:"0,0,3,3"});
  for (const payload of [{results:[]}, {results:[{layerId:0}]}]) {
    assert.equal(request.validate({json: () => payload}), true);
  }
  for (const payload of [null, {}, {results:null}, {results:42}, {results:[[]]}, {results:[null]},
                         {results:["x"]}, {error:{},results:[]}, {layers:[]}, {features:[]}]) {
    assert.equal(request.validate({json: () => payload}), false);
  }
  assert.equal(request.validate({json: () => { throw Error("invalid JSON"); }}), false);
}
"""
        subprocess.run(["node", "--input-type=module", "-e", script], check=True)
