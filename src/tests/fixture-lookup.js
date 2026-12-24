// Lookup oracles for generated map positions, from the pinned seed-42 fixture.
// Only k6 init reads the binary. The timed validation path does no I/O.
import { sha256 } from "k6/crypto";
import { expectedPointCount } from "./point-counts.js";

var POSITIONS_HASH = "7304b506c0e2050795e3fa126f823e5047b97d3bc0c43ae1eeeec762075c40b2";
var ROUNDING_PIXELS = 1;
var ORACLE_SERVERS = ["honua", "geoserver"];

function loadPositions() {
  if (!__ENV.GEOBENCH_POINT_FIXTURE_SHA256) {
    return null;
  }
  var bytes = open("./point-positions.bin", "b");
  if (sha256(bytes, "hex") !== POSITIONS_HASH) {
    throw new Error("Point positions do not match the pinned fixture");
  }
  return new Int32Array(bytes);
}

var positions = loadPositions();

function windowAround(lookup, radius) {
  var edges = lookup.bbox.split(",").map(Number);
  var pixelWidth = (edges[2] - edges[0]) / lookup.imageSize;
  var pixelHeight = (edges[3] - edges[1]) / lookup.imageSize;
  var x = edges[0] + lookup.column * pixelWidth;
  var y = edges[3] - lookup.row * pixelHeight;
  return [x - radius * pixelWidth, y - radius * pixelHeight, x + radius * pixelWidth, y + radius * pixelHeight];
}

// The same closed microdegree grid as the count index.
function containsPoint(bounds) {
  var grid = bounds.map(function (edge) { return Math.round(edge * 1e6); });
  return function (id) {
    var x = positions[2 * (id - 1)];
    var y = positions[2 * (id - 1) + 1];
    return grid[0] <= x && x <= grid[2] && grid[1] <= y && y <= grid[3];
  };
}

// The oracle covers the two servers whose search radius the harness sets.
export function hasLookupOracle() {
  return positions !== null && ORACLE_SERVERS.indexOf((__ENV.SERVER || "").toLowerCase()) !== -1;
}

// lookup: {bbox, imageSize, column, row, tolerance, limit}, with the position and tolerance in pixels
export function fixtureOracle(lookup) {
  var inner = windowAround(lookup, lookup.tolerance - ROUNDING_PIXELS);
  var outer = windowAround(lookup, lookup.tolerance + ROUNDING_PIXELS);
  return {
    limit: lookup.limit,
    requiredCount: expectedPointCount(inner),
    isRequired: containsPoint(inner),
    isAllowed: containsPoint(outer),
  };
}
