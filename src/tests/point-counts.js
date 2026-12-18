// Exact closed-interval counts for the pinned seed-42 fixture. Only k6 init
// reads the binary. The timed validation path does no I/O or fixture scans.
import { sha256 } from "k6/crypto";

var INDEX_HASH = "8ac6eb52d945d9f336530f190b91c29bfdc7213ef75968e788159c826e194435";

function popcount(bits) {
  bits -= (bits >>> 1) & 0x55555555;
  bits = (bits & 0x33333333) + ((bits >>> 2) & 0x33333333);
  return (((bits + (bits >>> 4)) & 0x0f0f0f0f) * 0x01010101) >>> 24;
}

// See scripts/point_counts.py for the binary layout and construction.
export function pointIndex(data) {
  var n = data[0];
  var levels = data[1];
  var temperatureStart = 2 + 10;
  var xStart = temperatureStart + 601;
  var yStart = xStart + n;
  var levelsStart = yStart + n;
  var stride = 1 + 2 * ((n >>> 5) + 1);
  if (n <= 0 || levels <= 0 || levels > 30 || data.length !== levelsStart + levels * stride) {
    throw new Error("Invalid point count index");
  }

  function lowerBound(start, target) {
    var left = 0;
    var right = n;
    while (left < right) {
      var mid = (left + right) >>> 1;
      if (data[start + mid] < target) {
        left = mid + 1;
      } else {
        right = mid;
      }
    }
    return left;
  }

  function onesBefore(level, pos) {
    var word = level + 1 + 2 * (pos >>> 5);
    return data[word] + popcount(data[word + 1] & ((1 << (pos & 31)) - 1));
  }

  // Count points in the X-sorted slice [left,right) with Y rank below end.
  // At each bit, either descend the zero partition, or add its population
  // to the answer and descend the one partition.
  function below(left, right, end) {
    var count = 0;
    var level = levelsStart;
    for (var bit = levels - 1; bit >= 0 && left < right; bit--, level += stride) {
      var a = onesBefore(level, left);
      var b = onesBefore(level, right);
      if (end & (1 << bit)) {
        count += right - left - (b - a);
        left = data[level] + a;
        right = data[level] + b;
      } else {
        left -= a;
        right -= b;
      }
    }
    return count;
  }

  return function (bounds, filter, categories) {
    if (bounds && !filter && bounds.length === 4 && bounds.every(Number.isFinite) &&
        bounds[0] <= bounds[2] && bounds[1] <= bounds[3]) {
      // Generated edges have 4 or 5 decimals, with at most 1e-10 degrees
      // of outward padding. Rounding recovers the same closed microdegree grid.
      var left = lowerBound(xStart, Math.round(bounds[0] * 1e6));
      var right = lowerBound(xStart, Math.round(bounds[2] * 1e6) + 1);
      var bottom = lowerBound(yStart, Math.round(bounds[1] * 1e6));
      var top = lowerBound(yStart, Math.round(bounds[3] * 1e6) + 1);
      return below(left, right, top) - below(left, right, bottom);
    }
    if (filter && !bounds) {
      if (filter.type === "eq" && filter.field === "category") {
        var index = categories.indexOf(filter.value);
        if (index >= 0 && index < 10) {
          return data[2 + index];
        }
      }
      if (filter.type === "between" && filter.field === "temperature") {
        var start = Math.round(filter.low * 10);
        if (start >= -200 && start <= 400 && Math.round(filter.high * 10) === start + 100) {
          return data[temperatureStart + start + 200];
        }
      }
    }
    throw new Error("Unsupported query for the pinned point fixture");
  };
}

function loadIndex() {
  if (!__ENV.GEOBENCH_POINT_FIXTURE_SHA256) {
    return null;
  }
  var bytes = open("./point-counts.bin", "b");
  if (sha256(bytes, "hex") !== INDEX_HASH) {
    throw new Error("Point index does not match the pinned fixture");
  }
  return pointIndex(new Int32Array(bytes));
}

var index = loadIndex();

export function expectedPointCount(bounds, filter, categories) {
  if (!index) {
    throw new Error("Missing point index");
  }
  return index(bounds, filter, categories);
}
