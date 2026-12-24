// Pure functions shared by preflight and sampled measured responses; also tested in Node.

function allowedCrsNames(outputCrs) {
  const normalized = String(outputCrs || 'EPSG:4326').toUpperCase();
  if (normalized === 'EPSG:3857' || normalized.endsWith('/3857')) {
    return {
      ogc: ['urn:ogc:def:crs:EPSG::3857', 'http://www.opengis.net/def/crs/EPSG/0/3857', 'EPSG:3857'],
      wkids: [3857, 102100],
      tolerance: 1e-2,
    };
  }
  return {
    ogc: ['urn:ogc:def:crs:OGC:1.3:CRS84', 'http://www.opengis.net/def/crs/OGC/1.3/CRS84',
      'urn:ogc:def:crs:EPSG::4326', 'http://www.opengis.net/def/crs/EPSG/0/4326', 'EPSG:4326'],
    wkids: [4326],
    tolerance: 1e-7,
  };
}

export function validContentCrs(value, outputCrs) {
  const crs = value.trim();
  const name = crs.startsWith('<') && crs.endsWith('>') ? crs.slice(1, -1) : crs;
  return allowedCrsNames(outputCrs).ogc.includes(name);
}

function compareCoordList(actual, expected, tolerance) {
  if (!Array.isArray(actual) || !Array.isArray(expected) || actual.length !== expected.length) return false;
  for (let i = 0; i < expected.length; i++) {
    const a = actual[i];
    const e = expected[i];
    if (Array.isArray(e)) {
      if (!compareCoordList(a, e, tolerance)) return false;
    } else {
      if (typeof a !== 'number' || !Number.isFinite(a) || Math.abs(a - e) > tolerance) return false;
    }
  }
  return true;
}

function compareRingIgnoreWinding(actualRing, expectedRing, tolerance) {
  if (!Array.isArray(actualRing) || !Array.isArray(expectedRing) || actualRing.length !== expectedRing.length) return false;
  if (compareCoordList(actualRing, expectedRing, tolerance)) return true;
  // Allow RFC 7946 ring-winding normalization (reversed vertex sequence).
  return compareCoordList([...actualRing].reverse(), expectedRing, tolerance);
}

function compareGeometry(actual, expected, protocol, crsSpec) {
  if (!actual || !expected) return 'wrong geometry type';
  if (protocol === 'gsr') {
    if (actual.spatialReference && !crsSpec.wkids.includes(actual.spatialReference.wkid)) return 'wrong CRS';
    if (expected.type === 'Point') {
      const coords = [actual.x, actual.y];
      if (typeof actual.x !== 'number' || typeof actual.y !== 'number') return 'wrong geometry type';
      return compareCoordList(coords, expected.coordinates, crsSpec.tolerance) ? null : 'wrong geometry';
    }
    if (expected.type === 'LineString') {
      if (!Array.isArray(actual.paths) || actual.paths.length !== 1) return 'wrong geometry type';
      return compareCoordList(actual.paths[0], expected.coordinates, crsSpec.tolerance) ? null : 'wrong geometry';
    }
    if (expected.type === 'Polygon') {
      if (!Array.isArray(actual.rings) || actual.rings.length !== expected.coordinates.length) return 'wrong geometry type';
      for (let r = 0; r < expected.coordinates.length; r++) {
        if (!compareRingIgnoreWinding(actual.rings[r], expected.coordinates[r], crsSpec.tolerance)) return 'wrong geometry';
      }
      return null;
    }
    if (expected.type === 'MultiPolygon') {
      const flatExpected = expected.coordinates.flat();
      if (!Array.isArray(actual.rings) || actual.rings.length !== flatExpected.length) return 'wrong geometry type';
      for (let r = 0; r < flatExpected.length; r++) {
        if (!compareRingIgnoreWinding(actual.rings[r], flatExpected[r], crsSpec.tolerance)) return 'wrong geometry';
      }
      return null;
    }
    return 'wrong geometry type';
  }

  if (actual.type !== expected.type || !Array.isArray(actual.coordinates)) return 'wrong geometry type';
  if (expected.type === 'Point') {
    if (actual.coordinates.length !== 2) return 'wrong geometry type';
    return compareCoordList(actual.coordinates, expected.coordinates, crsSpec.tolerance) ? null : 'wrong geometry';
  }
  if (expected.type === 'LineString' || expected.type === 'MultiPoint' || expected.type === 'MultiLineString') {
    return compareCoordList(actual.coordinates, expected.coordinates, crsSpec.tolerance) ? null : 'wrong geometry';
  }
  if (expected.type === 'Polygon') {
    if (actual.coordinates.length !== expected.coordinates.length) return 'wrong geometry';
    for (let r = 0; r < expected.coordinates.length; r++) {
      if (!compareRingIgnoreWinding(actual.coordinates[r], expected.coordinates[r], crsSpec.tolerance)) return 'wrong geometry';
    }
    return null;
  }
  if (expected.type === 'MultiPolygon') {
    if (actual.coordinates.length !== expected.coordinates.length) return 'wrong geometry';
    for (let p = 0; p < expected.coordinates.length; p++) {
      const actualPoly = actual.coordinates[p];
      const expectedPoly = expected.coordinates[p];
      if (!Array.isArray(actualPoly) || actualPoly.length !== expectedPoly.length) return 'wrong geometry';
      for (let r = 0; r < expectedPoly.length; r++) {
        if (!compareRingIgnoreWinding(actualPoly[r], expectedPoly[r], crsSpec.tolerance)) return 'wrong geometry';
      }
    }
    return null;
  }
  return 'wrong geometry type';
}

export function validateFeatureResponse(payload, expected, protocol, fields, options) {
  const opts = options || {};
  const requireExactCount = opts.requireExactCount !== false;
  const crsSpec = allowedCrsNames(opts.outputCrs);
  if (!payload || !Array.isArray(payload.features)) return 'missing feature collection';
  if (protocol === 'ogc') {
    if (payload.error !== undefined || payload.exceptions !== undefined) return 'OGC error response';
    if (payload.type !== 'FeatureCollection') return 'missing feature collection';
    if (requireExactCount && typeof payload.numberMatched !== 'number') return 'missing exact count metadata';
    // GeoServer may also report the total across all pages.
    if (payload.totalFeatures !== undefined && payload.totalFeatures !== expected.matched) return 'wrong totalFeatures';
  } else if (payload.error) {
    return 'missing feature collection';
  }
  if (payload.features.length !== expected.features.length) return 'wrong feature count';
  if (payload.numberReturned !== undefined && payload.numberReturned !== expected.features.length) return 'wrong numberReturned';
  if (payload.numberMatched !== undefined && payload.numberMatched !== expected.matched) return 'wrong numberMatched';
  if (payload.crs && !crsSpec.ogc.includes(payload.crs.properties && payload.crs.properties.name)) return 'wrong CRS';
  if (payload.spatialReference && !crsSpec.wkids.includes(payload.spatialReference.wkid)) return 'wrong CRS';
  const ids = new Set();
  for (let i = 0; i < payload.features.length; i++) {
    const feature = payload.features[i];
    if (!feature || (protocol === 'ogc' && feature.type !== 'Feature')) return 'malformed feature';
    const properties = protocol === 'ogc' ? feature.properties : feature.attributes;
    if (!properties || typeof properties !== 'object') return 'missing attributes';
    // GeoServer GSR adds a second identifier alongside the native key.
    const identifierAlias = protocol === 'gsr' && properties.objectid === properties.id;
    if (Object.keys(properties).some(k => k !== 'id' && !fields.includes(k) &&
        !(identifierAlias && k === 'objectid'))) return 'unexpected attribute';
    let id = properties.id;
    if (id === undefined && protocol === 'ogc') {
      const match = String(feature.id).match(/^(?:[a-z0-9_]+\.)?(\d+)$/i);
      id = match ? Number(match[1]) : undefined;
    }
    const row = expected.features[i];
    if (protocol === 'ogc') {
      const match = String(feature.id).match(/^(?:[a-z0-9_]+\.)?(\d+)$/i);
      if (!match || Number(match[1]) !== row.id) return 'wrong feature ID';
    }
    if (typeof id !== 'number' || id !== row.id || ids.has(id)) return 'wrong ID sequence';
    ids.add(id);
    for (const field of fields) {
      const value = properties[field];
      const want = row[field];
      if (field === 'created_at' || field === 'updated_at') {
        if (protocol === 'ogc' && typeof value !== 'string') return 'wrong date type';
        if (protocol === 'gsr' && typeof value !== 'number') return 'wrong date type';
        if (new Date(value).getTime() !== new Date(want).getTime()) return 'wrong date';
      } else if (typeof value !== typeof want || value !== want) return 'wrong attribute: ' + field;
    }
    const geomError = compareGeometry(feature.geometry, row.geometry, protocol, crsSpec);
    if (geomError) return geomError;
  }
  return null;
}
