// GeoBench: shared k6 helpers for comparable feature-service benchmarking.

import { deterministicChoice, deterministicRange } from "./deterministic.js";
import { expectedPointCount } from "./point-counts.js";

// Server registry — each entry defines how to reach the OGC API Features endpoint.
var SERVERS = {
  honua: {
    baseUrl: __ENV.HONUA_URL || "http://honua:8080",
    itemsPath: function (collection) {
      // Honua uses numeric layer IDs as collection identifiers
      var collectionId = __ENV.HONUA_COLLECTION_ID || "1";
      return "/ogc/features/collections/" + collectionId + "/items";
    },
    filterMode: "cql2",
    offsetParam: "offset",
    sortParam: "sortby",
  },
  geoserver: {
    baseUrl: __ENV.GEOSERVER_URL || "http://geoserver:8080",
    itemsPath: function (collection) {
      return (
        "/geoserver/ogc/features/v1/collections/geobench:" +
        collection +
        "/items"
      );
    },
    filterMode: "cql2",
    offsetParam: "startIndex",
    sortParam: "sortby",
  },
  qgis: {
    baseUrl: __ENV.QGIS_URL || "http://qgis-server:80",
    itemsPath: function (collection) {
      return "/wfs3/collections/" + collection + "/items";
    },
    filterMode: "wfs-fes",
    offsetParam: "offset",
    sortParam: "SORTBY",
    mapPath: __ENV.QGIS_MAP_PATH || "/etc/qgisserver/geobench.qgs",
  },
};

export var COLLECTION = __ENV.COLLECTION || "bench_points";
export var RESULT_LIMIT = parseInt(__ENV.RESULT_LIMIT || "100");
export var SORT_BY = __ENV.SORT_BY || "id";
export var BBOX_TOLERANCE_DEG = parseFloat(__ENV.BBOX_TOLERANCE_DEG || "0.0001");

function escapeXml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function escapeLikePrefix(prefix) {
  return String(prefix)
    .replace(/\\/g, "\\\\")
    .replace(/_/g, "\\_")
    .replace(/%/g, "\\%");
}

function quoteCqlLiteral(value) {
  return "'" + String(value).replace(/'/g, "''") + "'";
}

function normalizeFilterSpec(spec) {
  if (!spec) {
    return null;
  }

  if (spec.type === "between") {
    var low = parseFloat(spec.low.toFixed(1));
    var high = parseFloat(spec.high.toFixed(1));
    return {
      type: spec.type,
      field: spec.field,
      low: low,
      high: high,
    };
  }

  return spec;
}

function buildCql2Filter(spec) {
  if (!spec) {
    return null;
  }

  if (spec.type === "eq") {
    return spec.field + "=" + quoteCqlLiteral(spec.value);
  }

  if (spec.type === "between") {
    return (
      spec.field +
      " >= " + spec.low.toFixed(1) +
      " AND " +
      spec.field +
      " <= " + spec.high.toFixed(1)
    );
  }

  if (spec.type === "prefix") {
    return spec.field + " LIKE " + quoteCqlLiteral(escapeLikePrefix(spec.prefix) + "%");
  }

  throw new Error("Unsupported CQL2 filter spec: " + JSON.stringify(spec));
}

function buildQgisFilterXml(spec) {
  if (!spec) {
    return null;
  }

  if (spec.type === "eq") {
    return (
      '<Filter xmlns="http://www.opengis.net/ogc">' +
      "<PropertyIsEqualTo>" +
      "<PropertyName>" + escapeXml(spec.field) + "</PropertyName>" +
      "<Literal>" + escapeXml(spec.value) + "</Literal>" +
      "</PropertyIsEqualTo>" +
      "</Filter>"
    );
  }

  if (spec.type === "between") {
    return (
      '<Filter xmlns="http://www.opengis.net/ogc">' +
      "<PropertyIsBetween>" +
      "<PropertyName>" + escapeXml(spec.field) + "</PropertyName>" +
      "<LowerBoundary><Literal>" + escapeXml(spec.low.toFixed(1)) + "</Literal></LowerBoundary>" +
      "<UpperBoundary><Literal>" + escapeXml(spec.high.toFixed(1)) + "</Literal></UpperBoundary>" +
      "</PropertyIsBetween>" +
      "</Filter>"
    );
  }

  if (spec.type === "prefix") {
    return (
      '<Filter xmlns="http://www.opengis.net/ogc">' +
      '<PropertyIsLike wildCard="%" singleChar="_" escapeChar="\\">' +
      "<PropertyName>" + escapeXml(spec.field) + "</PropertyName>" +
      "<Literal>" + escapeXml(escapeLikePrefix(spec.prefix) + "%") + "</Literal>" +
      "</PropertyIsLike>" +
      "</Filter>"
    );
  }

  throw new Error("Unsupported QGIS filter spec: " + JSON.stringify(spec));
}

// data/small/generate.py seeds gap-free IDs from 1 and feature_<id> names.
// Its --count is configurable. Only the pinned SQL fixes the population.
var FIXTURE_ROWS = 100000;
var FIXTURE_SHA256 = "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276";

function withinBounds(coords, bounds, tolerance) {
  return coords[0] >= bounds[0] - tolerance && coords[0] <= bounds[2] + tolerance &&
    coords[1] >= bounds[1] - tolerance && coords[1] <= bounds[3] + tolerance;
}

function matchesFilter(properties, filter) {
  var value = properties[filter.field];
  if (filter.type === "eq") {
    return value === filter.value;
  }
  if (filter.type === "between") {
    return Number.isFinite(value) && value >= filter.low && value <= filter.high;
  }
  return filter.type === "prefix" && typeof value === "string" &&
    value.indexOf(filter.prefix) === 0;
}

function fixtureProperties(properties) {
  return Object.keys(properties).length === 11 &&
    properties.feature_name === "feature_" + properties.id &&
    typeof properties.category === "string" && typeof properties.status === "string" &&
    Number.isSafeInteger(properties.priority) && Number.isFinite(properties.temperature) &&
    Number.isSafeInteger(properties.population) && typeof properties.country_code === "string" &&
    typeof properties.created_at === "string" && typeof properties.updated_at === "string" &&
    typeof properties.description === "string";
}

function pointId(feature, collection, strict) {
  var id = feature.properties.id;
  if (!strict && id === undefined && feature.id !== undefined) {
    // Some non-matched adapters expose only the GeoJSON feature ID.
    var suffix = String(feature.id).split(".").pop();
    id = Number(suffix);
  }
  if (!Number.isSafeInteger(id) || id <= 0) {
    return null;
  }
  if ((!strict && feature.id === undefined) || feature.id === id || feature.id === String(id) ||
      feature.id === collection + "." + id || feature.id === "default." + collection + "." + id) {
    return id;
  }
  return null;
}

// Count the IDs whose decimal representation starts with the given digits.
// The benchmark includes "feature_0", which legitimately has zero matches.
function fixturePrefixCount(prefix) {
  var digits = prefix.slice("feature_".length);
  if (digits[0] === "0") {
    return 0;
  }
  var count = 0;
  for (var first = Number(digits), end = first + 1; first <= FIXTURE_ROWS; first *= 10, end *= 10) {
    count += Math.min(end, FIXTURE_ROWS + 1) - first;
  }
  return count;
}

// requireTotal demands a numeric total. A total that is present must always agree.
function validCounts(payload, requireTotal, expected, offset, limit) {
  var returned = payload.features.length;
  var matched = payload.numberMatched;
  var total = payload.totalFeatures;
  if (returned > limit ||
      ((requireTotal || payload.numberReturned !== undefined) && payload.numberReturned !== returned)) {
    return false;
  }
  if (requireTotal || (matched !== undefined && matched !== "unknown")) {
    if (!Number.isSafeInteger(matched) || matched < 0) {
      return false;
    }
    if (expected !== undefined && matched !== expected) {
      return false;
    }
    expected = matched;
  }
  if (total !== undefined && (requireTotal || total !== "unknown")) {
    if (!Number.isSafeInteger(total) || total < 0 || (expected !== undefined && total !== expected)) {
      return false;
    }
    expected = total;
  }
  return expected === undefined || returned === Math.min(limit, Math.max(0, expected - offset));
}

// Shared by the timed OGC API Features and WFS workloads. Check the envelope
// before iterating: a parser failure or missing array is never an empty query.
export function pointCollectionValidator(options) {
  var limit = options.limit;
  var page = options.offset !== undefined && options.offset !== null;
  var offset = page ? options.offset : 0;
  var filter = options.filterSpec;
  var bounds = options.bbox ? options.bbox.split(",").map(Number) : null;
  var fixture = options.collection === "bench_points";
  var pinned = fixture && __ENV.GEOBENCH_POINT_FIXTURE_SHA256 === FIXTURE_SHA256;
  var strict = fixture && options.exact;
  // QGIS filters through WFS 1.1.0, whose responses need not hold a total.
  var requireTotal = options.exact && __ENV.SERVER !== "qgis";
  var anchors = fixture && bounds && !filter && options.anchors;
  var unfiltered = !bounds && !filter;
  var expected;
  if (pinned && unfiltered && (page || strict)) {
    expected = FIXTURE_ROWS;
  } else if (pinned && strict && !bounds && filter && filter.type === "prefix" &&
             filter.field === "feature_name" && /^feature_[0-9]+$/.test(filter.prefix)) {
    expected = fixturePrefixCount(filter.prefix);
  } else if (pinned && strict && !page &&
             (!__ENV.SERVER || __ENV.SERVER === "honua" || __ENV.SERVER === "geoserver")) {
    expected = expectedPointCount(bounds, filter, CATEGORIES);
  }

  return function (response) {
    if (!response) {
      return false;
    }
    var headers = response.headers;
    var encoding = headers && headers["Content-Encoding"];
    if (options.exact && encoding !== undefined && String(encoding).trim().toLowerCase() !== "identity") {
      return false;
    }
    var payload;
    try {
      payload = response.json();
    } catch (err) {
      return false;
    }
    if (!payload || payload.type !== "FeatureCollection" || !Array.isArray(payload.features) ||
        payload.error !== undefined || payload.exceptions !== undefined ||
        !validCounts(payload, requireTotal, expected, offset, limit) ||
        (pinned && strict && payload.numberMatched > FIXTURE_ROWS)) {
      return false;
    }
    var features = payload.features;
    // For custom seeds only an unfiltered total bounds the IDs. validCounts
    // already checked that any numeric total agrees with the returned window.
    var population = pinned ? FIXTURE_ROWS : undefined;
    if (fixture && !pinned && unfiltered) {
      if (Number.isSafeInteger(payload.numberMatched)) {
        population = payload.numberMatched;
      } else if (Number.isSafeInteger(payload.totalFeatures)) {
        population = payload.totalFeatures;
      }
    }
    var pastEnd = page && population > 0 && offset >= population;
    if (unfiltered && ((!pastEnd && features.length === 0) ||
        (page && population === undefined && features.length !== limit))) {
      return false;
    }
    var seen = new Set();
    for (var i = 0; i < features.length; i++) {
      var feature = features[i];
      if (!feature || feature.type !== "Feature" || !feature.geometry || feature.geometry.type !== "Point" ||
          !feature.properties || typeof feature.properties !== "object" || Array.isArray(feature.properties)) {
        return false;
      }
      var coords = feature.geometry.coordinates;
      var id = pointId(feature, options.collection, strict);
      if (!Array.isArray(coords) || coords.length !== 2 ||
          !Number.isFinite(coords[0]) || !Number.isFinite(coords[1]) ||
          Math.abs(coords[0]) > 180 || Math.abs(coords[1]) > 90 ||
          id === null || seen.has(id) || (page && id !== offset + i + 1) ||
          (strict && ((population !== undefined && id > population) || !fixtureProperties(feature.properties))) ||
          (bounds && !withinBounds(coords, bounds, BBOX_TOLERANCE_DEG)) ||
          (filter && !matchesFilter(feature.properties, filter))) {
        return false;
      }
      if (anchors && id <= anchors.length &&
          (Math.abs(coords[0] - anchors[id - 1].lon) > BBOX_TOLERANCE_DEG ||
           Math.abs(coords[1] - anchors[id - 1].lat) > BBOX_TOLERANCE_DEG)) {
        return false;
      }
      seen.add(id);
    }
    // An unsorted, truncated WFS page may omit an anchor. A complete
    // response must include every known seed row inside the requested box.
    if (anchors && (features.length < limit || payload.numberMatched === features.length)) {
      for (var j = 0; j < anchors.length; j++) {
        if (withinBounds([anchors[j].lon, anchors[j].lat], bounds, 0) && !seen.has(j + 1)) {
          return false;
        }
      }
    }
    return true;
  };
}

export function getServer() {
  var name = __ENV.SERVER || "honua";
  var server = SERVERS[name];
  if (!server) {
    throw new Error("Unknown server: " + name + ". Use: honua, geoserver, qgis");
  }
  return { name: name, config: server };
}

/**
 * Build a comparable feature request URL for the selected server.
 *
 * @param {Object} params - Query parameters.
 * @param {string} [params.bbox] - Bounding box (minx,miny,maxx,maxy).
 * @param {Object} [params.filterSpec] - Logical filter description.
 * @param {number} [params.limit] - Max features to return.
 * @param {number} [params.offset] - Pagination offset.
 * @returns {Object} Request metadata including URL and validator.
 */
export function buildItemsUrl(params) {
  params = params || {};
  var server = getServer();
  var limit = params.limit || RESULT_LIMIT;
  var filterSpec = normalizeFilterSpec(params.filterSpec || null);
  var url;

  if (filterSpec && server.config.filterMode === "wfs-fes") {
    url = server.config.baseUrl + "/ows/";
    url += "?MAP=" + encodeURIComponent(server.config.mapPath);
    url += "&SERVICE=WFS";
    url += "&VERSION=1.1.0";
    url += "&REQUEST=GetFeature";
    url += "&TYPENAME=" + encodeURIComponent(COLLECTION);
    url += "&MAXFEATURES=" + limit;
    url += "&OUTPUTFORMAT=" + encodeURIComponent("application/vnd.geo+json");
    url += "&FILTER=" + encodeURIComponent(buildQgisFilterXml(filterSpec));
  } else {
    url = server.config.baseUrl + server.config.itemsPath(COLLECTION);
    url += "?f=json";
    url += "&limit=" + limit;

    if (params.bbox) {
      url += "&bbox=" + params.bbox;
    }

    if (filterSpec && server.config.filterMode === "cql2") {
      url += "&filter=" + encodeURIComponent(buildCql2Filter(filterSpec));
      url += "&filter-lang=cql2-text";
    }

    if (params.offset) {
      url += "&" + (server.config.offsetParam || "offset") + "=" + params.offset;
    }
  }

  if (
    params.offset !== undefined &&
    params.offset !== null &&
    server.config.sortParam
  ) {
    url += "&" + server.config.sortParam + "=" + encodeURIComponent(SORT_BY);
  }

  return {
    url: url,
    name: server.name + ":" + COLLECTION,
    validate: pointCollectionValidator({
      limit: limit,
      offset: params.offset,
      bbox: params.bbox,
      filterSpec: filterSpec,
      collection: COLLECTION,
      exact: __ENV.HONUA_NUMBER_MATCHED_POLICY === "Exact",
    }),
  };
}

/**
 * Standard response checks for feature-service requests.
 */
var loggedFailure = false;
export function ogcChecks(request) {
  return {
    "status is 200": function (r) {
      if (r.status !== 200 && __ENV.LOG_FAILURES === "1" && !loggedFailure) {
        loggedFailure = true;
        console.warn("First failed feature request: status=" + r.status + " vu=" + __VU + " iteration=" + __ITER);
      }
      return r.status === 200;
    },
    "response matches request": function (r) {
      var valid = !!request && typeof request.validate === "function" && request.validate(r);
      if (!valid && r && r.status === 200 && __ENV.LOG_FAILURES === "1" && !loggedFailure) {
        loggedFailure = true;
        console.warn("First invalid feature response: status=200 vu=" + __VU + " iteration=" + __ITER);
      }
      return valid;
    },
  };
}

// Dataset categories and hotspots (match data/small/generate.py distributions)
export var CATEGORIES = [
  "park", "building", "road", "bridge", "water",
  "forest", "farm", "commercial", "residential", "industrial",
];

export var HOTSPOTS = [
  { lon: -73.98, lat: 40.75 },  // NYC
  { lon: 2.35, lat: 48.86 },    // Paris
  { lon: 139.69, lat: 35.69 },  // Tokyo
  { lon: -46.63, lat: -23.55 }, // Sao Paulo
  { lon: 151.21, lat: -33.87 }, // Sydney
];

/**
 * Generate a deterministic bounding box centered near a hotspot.
 * @param {number} sizeDeg - Size of the bbox in degrees.
 * @param {number} [salt] - Scenario-specific salt for reproducible variation.
 * @returns {string} "minx,miny,maxx,maxy"
 */
export function randomBbox(sizeDeg, salt) {
  var center = deterministicChoice(HOTSPOTS, salt || 0);
  var half = sizeDeg / 2;
  var jitter = deterministicRange(-half, half, (salt || 0) ^ 0x9e3779b9);
  var minLon = Math.max(-180, center.lon - half + jitter);
  var minLat = Math.max(-90, center.lat - half + jitter);
  var maxLon = Math.min(180, minLon + sizeDeg);
  var maxLat = Math.min(90, minLat + sizeDeg);
  return (
    minLon.toFixed(4) + "," + minLat.toFixed(4) + "," +
    maxLon.toFixed(4) + "," + maxLat.toFixed(4)
  );
}

// Only for generated standard OGC point searches. GeoServer 3.0.3 rolls
// longitude even inside [-180, 180], which can move a closed edge inward.
// Four-decimal edges and six-decimal points make a 1e-10 degree outward
// shift membership-preserving. Keep explicit requests and other data intact.
export function randomPointBbox(sizeDeg, salt) {
  var raw = randomBbox(sizeDeg, salt);
  if (COLLECTION !== "bench_points" || __ENV.HONUA_NUMBER_MATCHED_POLICY !== "Exact" ||
      __ENV.GEOBENCH_POINT_FIXTURE_SHA256 !== FIXTURE_SHA256 ||
      (__ENV.SERVER && __ENV.SERVER !== "honua" && __ENV.SERVER !== "geoserver")) {
    return raw;
  }
  var edges = raw.split(",");
  edges[0] = Math.max(-180, Number(edges[0]) - 1e-10).toFixed(10);
  edges[2] = Math.min(180, Number(edges[2]) + 1e-10).toFixed(10);
  return edges.join(",");
}
