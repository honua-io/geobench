// Lookup positions and oracles for generated map views, from the pinned seed-42 fixture.
// Only k6 init reads the binary. The timed validation path does no I/O.
import { sha256 } from "k6/crypto";
import { deterministicInt, deterministicRange } from "./deterministic.js";
import { HOTSPOTS, randomBbox } from "./helpers.js";

var POSITIONS_HASH = "6d249877cfffdad3971705014317ecb7a9918a282d01db912cc9aa8c64d3defe";
var STRIP_MICRODEGREES = 100000; // as in scripts/point_counts.py
var ROUNDING_PIXELS = 1;
var ORACLE_SERVERS = ["honua", "geoserver"];
var HOTSPOT_RADIUS_DEG = 5;
var FEATURE_SALT = 0x9e3779b9;
var COLUMN_SALT = 0x51ed270b;
var ROW_SALT = 0x2545f491;

// The file holds the longitude and latitude of each feature by its number, then
// the feature numbers by strip of longitude and by latitude within a strip.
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
var featureCount = positions === null ? 0 : positions.length / 3;

function longitude(id) { return positions[2 * (id - 1)]; }
function latitude(id) { return positions[2 * (id - 1) + 1]; }
function rankedId(rank) { return positions[2 * featureCount + rank]; }
function strip(microdegrees) { return Math.floor(microdegrees / STRIP_MICRODEGREES); }

function firstRank(column, south) {
  var left = 0;
  var right = featureCount;
  while (left < right) {
    var mid = (left + right) >>> 1;
    var offset = strip(longitude(rankedId(mid))) - column;
    if (offset < 0 || (offset === 0 && latitude(rankedId(mid)) < south)) {
      left = mid + 1;
    } else {
      right = mid;
    }
  }
  return left;
}

// The closed microdegree square around a position. radius is in degrees, one per axis.
function gridSquare(x, y, radius) {
  return [x - radius[0], y - radius[1], x + radius[0], y + radius[1]]
    .map(function (edge) { return Math.round(edge * 1e6); });
}

function contains(grid, id) {
  return grid[0] <= longitude(id) && longitude(id) <= grid[2] && grid[1] <= latitude(id) && latitude(id) <= grid[3];
}

function featuresWithin(grid) {
  var ids = [];
  for (var column = strip(grid[0]); column <= strip(grid[2]); column++) {
    for (var rank = firstRank(column, grid[1]); rank < featureCount; rank++) {
      var id = rankedId(rank);
      if (strip(longitude(id)) !== column || latitude(id) > grid[3]) break;
      if (contains(grid, id)) ids.push(id);
    }
  }
  return ids;
}

var hotspotFeatures = positions === null ? [] : HOTSPOTS.map(function (spot) {
  return featuresWithin(gridSquare(spot.lon, spot.lat, [HOTSPOT_RADIUS_DEG, HOTSPOT_RADIUS_DEG]));
});

function bboxAroundFeature(view) {
  var candidates = hotspotFeatures[deterministicInt(hotspotFeatures.length, view.salt)];
  var id = candidates[deterministicInt(candidates.length, view.salt ^ FEATURE_SALT)];
  var pixel = view.sizeDeg / view.imageSize;
  var column = view.column + deterministicRange(-0.5, 0.5, view.salt ^ COLUMN_SALT);
  var row = view.row + deterministicRange(-0.5, 0.5, view.salt ^ ROW_SALT);
  var west = longitude(id) / 1e6 - column * pixel;
  var north = latitude(id) / 1e6 + row * pixel;
  return [west, north - view.sizeDeg, west + view.sizeDeg, north]
    .map(function (edge) { return edge.toFixed(6); }).join(",");
}

// view: {sizeDeg, salt, imageSize, column, row}, with the lookup position in pixels.
// With the pinned fixture, a feature lies within half a pixel of the position on each axis.
export function lookupBbox(view) {
  return positions === null ? randomBbox(view.sizeDeg, view.salt) : bboxAroundFeature(view);
}

// The oracle covers the two servers whose search radius the harness sets.
export function hasLookupOracle() {
  return positions !== null && ORACLE_SERVERS.indexOf((__ENV.SERVER || "").toLowerCase()) !== -1;
}

// A search may be a circle or a square. Features within the smallest circle are required.
// Features outside the largest square are wrong.
// lookup: {bbox, imageSize, column, row, tolerance, limit}, with the position and tolerance in pixels
export function fixtureOracle(lookup) {
  var edges = lookup.bbox.split(",").map(Number);
  var pixel = [(edges[2] - edges[0]) / lookup.imageSize, (edges[3] - edges[1]) / lookup.imageSize];
  var x = edges[0] + lookup.column * pixel[0];
  var y = edges[3] - lookup.row * pixel[1];
  function squareOf(pixels) {
    return gridSquare(x, y, [pixels * pixel[0], pixels * pixel[1]]);
  }
  var outer = squareOf(lookup.tolerance + ROUNDING_PIXELS);
  var inner = lookup.tolerance - ROUNDING_PIXELS;
  return {
    limit: lookup.limit,
    allows: function (id) { return contains(outer, id); },
    required: function () {
      return featuresWithin(squareOf(inner)).filter(function (id) {
        return Math.hypot((longitude(id) / 1e6 - x) / pixel[0], (latitude(id) / 1e6 - y) / pixel[1]) <= inner;
      });
    },
  };
}
