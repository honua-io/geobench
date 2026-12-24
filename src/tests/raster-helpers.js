// GeoBench: shared helpers for raster/map benchmarks.

import { randomBbox } from "./helpers.js";

export var NATIVE256_BBOX = "-61.1,18.3,-48.3,31.1";

var PNG_SIGNATURE = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
var PNG_IEND = [0, 0, 0, 0, 0x49, 0x45, 0x4e, 0x44, 0xae, 0x42, 0x60, 0x82];

var SERVERS = {
  geoserver: {
    baseUrl: __ENV.GEOSERVER_URL || "http://geoserver:8080",
    layer: __ENV.GEOSERVER_WMS_LAYER || "geobench:bench_points",
    path: __ENV.GEOSERVER_WMS_PATH || "/geoserver/wms",
    kind: "wms",
  },
  geoserver_gsr: {
    baseUrl: __ENV.GEOSERVER_GSR_URL || __ENV.GEOSERVER_URL || "http://geoserver:8080",
    path: "/geoserver/gsr/services/" + encodeURIComponent(__ENV.GEOSERVER_GSR_SERVICE || "geobench") + "/MapServer/export",
    kind: "export",
  },
  qgis: {
    baseUrl: __ENV.QGIS_URL || "http://qgis-server:80",
    layer: __ENV.QGIS_WMS_LAYER || "bench_points",
    path: __ENV.QGIS_WMS_PATH || "/ows/",
    mapPath: __ENV.QGIS_MAP_PATH || "/etc/qgisserver/geobench.qgs",
    kind: "wms",
  },
  honua: {
    baseUrl: __ENV.HONUA_URL || "http://honua:8080",
    path: "/rest/services/" + encodeURIComponent(__ENV.HONUA_GSR_SERVICE_ID || __ENV.HONUA_SERVICE_NAME || "default") + "/MapServer/export",
    kind: "export",
  },
  honua_wms: {
    baseUrl: __ENV.HONUA_URL || "http://honua:8080",
    layer: __ENV.HONUA_WMS_LAYER || "default:bench_points",
    path: __ENV.HONUA_WMS_PATH || "/ogc/services/default/wms",
    kind: "wms",
  },
};

export var RASTER_SIZES = {
  small: 0.1,
  medium: 5.0,
  large: 30.0,
};

export function getRasterServer(name) {
  var server = SERVERS[name];
  if (!server) {
    throw new Error("Unknown raster server: " + name);
  }
  return { name: name, config: server };
}

export function toBytes(body) {
  if (!body) {
    return new Uint8Array(0);
  }

  if (typeof body === "string") {
    var bytes = new Uint8Array(body.length);
    for (var i = 0; i < body.length; i++) {
      bytes[i] = body.charCodeAt(i) & 0xff;
    }
    return bytes;
  }

  if (ArrayBuffer.isView(body)) {
    return new Uint8Array(body.buffer, body.byteOffset, body.byteLength);
  }

  if (body instanceof ArrayBuffer) {
    return new Uint8Array(body);
  }

  if (body.byteLength !== undefined) {
    return new Uint8Array(body);
  }

  return new Uint8Array(0);
}

export function parsePngDimensions(body) {
  var bytes = toBytes(body);
  if (bytes.length < 24) {
    return null;
  }

  for (var i = 0; i < PNG_SIGNATURE.length; i++) {
    if (bytes[i] !== PNG_SIGNATURE[i]) {
      return null;
    }
  }

  if (
    bytes[12] !== 0x49 ||
    bytes[13] !== 0x48 ||
    bytes[14] !== 0x44 ||
    bytes[15] !== 0x52
  ) {
    return null;
  }

  var width =
    (bytes[16] << 24) |
    (bytes[17] << 16) |
    (bytes[18] << 8) |
    bytes[19];
  var height =
    (bytes[20] << 24) |
    (bytes[21] << 16) |
    (bytes[22] << 8) |
    bytes[23];

  return {
    width: width >>> 0,
    height: height >>> 0,
  };
}

// Read the primary image directory without decoding or copying the pixel payload.
export function parseTiffDimensions(body) {
  var bytes = toBytes(body);
  if (bytes.length < 8 || bytes[0] !== bytes[1] ||
      (bytes[0] !== 0x49 && bytes[0] !== 0x4d)) return null;
  var view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  var le = bytes[0] === 0x49;
  var version = view.getUint16(2, le);
  var big = version === 43;
  if (!big && version !== 42) return null;
  if (big && (bytes.length < 16 || view.getUint16(4, le) !== 8 || view.getUint16(6, le) !== 0)) return null;

  function uint64(pos) {
    var hi = view.getUint32(pos + (le ? 4 : 0), le);
    var lo = view.getUint32(pos + (le ? 0 : 4), le);
    return hi * 4294967296 + lo;
  }
  var offset = big ? uint64(8) : view.getUint32(4, le);
  var countSize = big ? 8 : 2;
  var entrySize = big ? 20 : 12;
  if (offset < (big ? 16 : 8) || offset > bytes.length - countSize) return null;
  var count = big ? uint64(offset) : view.getUint16(offset, le);
  var first = offset + countSize;
  if (count > Math.floor((bytes.length - first - (big ? 8 : 4)) / entrySize)) return null;
  var width = 0;
  var height = 0;
  for (var i = 0; i < count; i++) {
    var entry = first + i * entrySize;
    var tag = view.getUint16(entry, le);
    if (tag !== 256 && tag !== 257) continue;
    var type = view.getUint16(entry + 2, le);
    var length = big ? uint64(entry + 4) : view.getUint32(entry + 4, le);
    if (length !== 1 || (type !== 3 && type !== 4 && !(big && type === 16))) return null;
    var pos = entry + (big ? 12 : 8);
    var value = type === 3 ? view.getUint16(pos, le) : type === 4 ? view.getUint32(pos, le) : uint64(pos);
    if (!Number.isSafeInteger(value) || value <= 0) return null;
    if (tag === 256) width = value;
    else height = value;
    if (width && height) return { width: width, height: height };
  }
  return null;
}

export function buildBbox(sizeDeg, salt) {
  return randomBbox(sizeDeg, salt);
}

// Coverage windows use the northwest source cell edge shared by all fixed scenarios.
export function coverageBbox(sizeDeg, salt, fixedBbox) {
  var mode = __ENV.RASTER_WINDOW_MODE || "moving";
  if (mode !== "moving" && mode !== "aligned") throw new Error("Unknown raster window mode: " + mode);
  if (fixedBbox) return fixedBbox;
  if (mode === "moving") return buildBbox(sizeDeg, salt);
  return ["-61.1", (31.1 - sizeDeg).toFixed(1), (-61.1 + sizeDeg).toFixed(1), "31.1"].join(",");
}

function parseBbox(bbox) {
  var parts = String(bbox).split(",").map(function (value) {
    return parseFloat(value);
  });

  if (parts.length !== 4 || parts.some(function (value) { return !Number.isFinite(value); })) {
    throw new Error("Invalid bbox: " + bbox);
  }

  return {
    minLon: parts[0],
    minLat: parts[1],
    maxLon: parts[2],
    maxLat: parts[3],
  };
}

function lonLatToWebMercator(lon, lat) {
  var originShift = 20037508.342789244;
  var clampedLat = Math.max(Math.min(lat, 85.05112878), -85.05112878);
  var x = lon * originShift / 180.0;
  var y = Math.log(Math.tan((90 + clampedLat) * Math.PI / 360.0)) / (Math.PI / 180.0);
  y = y * originShift / 180.0;
  return { x: x, y: y };
}

export function reprojectBbox(bbox, targetCrs) {
  var normalizedCrs = String(targetCrs || "CRS:84").toUpperCase();
  if (normalizedCrs === "CRS:84" || normalizedCrs === "EPSG:4326") {
    return bbox;
  }

  if (normalizedCrs !== "EPSG:3857") {
    throw new Error("Unsupported raster reprojection target: " + targetCrs);
  }

  var bounds = parseBbox(bbox);
  var min = lonLatToWebMercator(bounds.minLon, bounds.minLat);
  var max = lonLatToWebMercator(bounds.maxLon, bounds.maxLat);
  return [min.x, min.y, max.x, max.y]
    .map(function (value) {
      return value.toFixed(3);
    })
    .join(",");
}

export function buildProjectedBbox(sizeDeg, salt, targetCrs) {
  return reprojectBbox(buildBbox(sizeDeg, salt), targetCrs);
}

// Check every response, including those whose pixels are not sampled for
// replay. A truncated PNG may still declare the right size in its IHDR.
function hasPngTerminator(bytes) {
  var offset = bytes.length - PNG_IEND.length;
  // A signature + IHDR uses 33 bytes. Even a single IDAT needs 12 bytes
  // of framing plus its compressed payload before IEND.
  if (offset <= 33 + 12) return false;
  for (var i = 0; i < PNG_IEND.length; i++) {
    if (bytes[offset + i] !== PNG_IEND[i]) return false;
  }
  return true;
}

export function validateImageResponse(response, expectedSize) {
  var contentType = (response.headers["Content-Type"] || response.headers["content-type"] || "")
    .toLowerCase();
  var bodyBytes = toBytes(response.body);
  var dimensions = parsePngDimensions(bodyBytes);

  return {
    ok:
      response.status === 200 &&
      contentType.indexOf("image/png") !== -1 &&
      hasPngTerminator(bodyBytes) &&
      dimensions !== null &&
      (!expectedSize || (
        dimensions.width === expectedSize.width &&
        dimensions.height === expectedSize.height
      )),
    details: {
      contentType: contentType,
      bodyBytes: bodyBytes.length,
      dimensions: dimensions,
    },
  };
}

export function buildMapRequest(serverName, params) {
  params = params || {};
  var server = getRasterServer(serverName);
  var targetCrs = params.crs || "CRS:84";

  if (server.config.kind === "wms") {
    var url = server.config.baseUrl + server.config.path;
    if (server.config.mapPath) {
      url += "?MAP=" + encodeURIComponent(server.config.mapPath);
      url += "&SERVICE=WMS";
    } else {
      url += "?SERVICE=WMS";
    }
    url += "&VERSION=1.3.0";
    url += "&REQUEST=GetMap";
    url += "&LAYERS=" + encodeURIComponent(server.config.layer);
    url += "&STYLES=";
    url += "&CRS=" + encodeURIComponent(targetCrs);
    url += "&BBOX=" + params.bbox;
    url += "&WIDTH=" + params.width;
    url += "&HEIGHT=" + params.height;
    url += "&FORMAT=image/png";
    url += "&TRANSPARENT=true";
    return {
      url: url,
      name: server.name + ":getmap",
      expectedSize: { width: params.width, height: params.height },
    };
  }

  if (server.config.kind === "export") {
    var exportUrl = server.config.baseUrl + server.config.path;
    exportUrl += "?bbox=" + params.bbox;
    exportUrl += "&bboxSR=" + encodeURIComponent(params.bboxSrid || 4326);
    exportUrl += "&imageSR=" + encodeURIComponent(params.imageSrid || params.bboxSrid || 4326);
    exportUrl += "&size=" + params.width + "," + params.height;
    exportUrl += "&format=png";
    exportUrl += "&transparent=true";
    exportUrl += "&f=image";
    return {
      url: exportUrl,
      name: server.name + ":export",
      expectedSize: { width: params.width, height: params.height },
    };
  }

  throw new Error("Unsupported raster server kind: " + server.config.kind);
}

export function buildGetFeatureInfoRequest(serverName, params) {
  params = params || {};
  var server = getRasterServer(serverName);

  if (server.config.kind !== "wms") {
    throw new Error("GetFeatureInfo is supported only for WMS servers");
  }

  var width = params.width || 256;
  var height = params.height || 256;
  var layer = server.config.layer;
  var bbox = params.bbox;

  if (!bbox) {
    throw new Error("GetFeatureInfo request requires bbox");
  }

  var url = server.config.baseUrl + server.config.path;
  if (server.config.mapPath) {
    url += "?MAP=" + encodeURIComponent(server.config.mapPath);
    url += "&SERVICE=WMS";
  } else {
    url += "?SERVICE=WMS";
  }
  url += "&VERSION=1.3.0";
  url += "&REQUEST=GetFeatureInfo";
  url += "&LAYERS=" + encodeURIComponent(layer);
  url += "&STYLES=";
  url += "&QUERY_LAYERS=" + encodeURIComponent(layer);
  url += "&CRS=" + encodeURIComponent(params.crs || "CRS:84");
  url += "&BBOX=" + bbox;
  url += "&WIDTH=" + width;
  url += "&HEIGHT=" + height;
  url += "&INFO_FORMAT=" + encodeURIComponent(params.infoFormat || "application/json");
  url += "&I=" + (params.i || 128);
  url += "&J=" + (params.j || 128);
  url += "&FEATURE_COUNT=" + (params.featureCount || 10);
  return {
    url: url,
    name: server.name + ":getfeatureinfo",
    expectedSize: {
      width: width,
      height: height,
    },
  };
}

export function buildQgisMapRequest(bbox, width, height) {
  return buildMapRequest("qgis", {
    bbox: bbox,
    width: width,
    height: height,
  });
}
