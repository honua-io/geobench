// Checks the features a map lookup returned against the pinned fixture.
//
// Each product rounds the lookup position and the edge of its search its own way,
// so an oracle names the features no rounding can miss (required) and those no
// rounding can add (allowed). Neither server is compared with the other's pick.

var FEATURE_NAME = /^feature_([1-9][0-9]*)$/;

function fixtureId(properties) {
  var match = FEATURE_NAME.exec(String((properties || {}).feature_name));
  return match ? Number(match[1]) : null;
}

export function returnedIds(propertyRows) {
  return propertyRows.map(fixtureId).sort(function (a, b) { return a - b; });
}

// oracle: {limit, allows(id), required()}
export function lookupFailure(ids, oracle) {
  if (ids.indexOf(null) !== -1) return "feature without a fixture name";
  if (new Set(ids).size !== ids.length) return "repeated feature";
  if (ids.length > oracle.limit) return "more features than requested";
  if (!ids.every(oracle.allows)) return "feature outside the lookup position";
  if (ids.length < oracle.limit && !oracle.required().every(function (id) { return ids.indexOf(id) !== -1; })) {
    return "missing feature at the lookup position";
  }
  return null;
}

// Below its limit a lookup must return the same features every time. At the
// limit the server may pick any of the allowed ones, so only the count is fixed.
export function lookupSignature(ids, limit) {
  return ids.length < limit ? ids.join(",") : ids.length + " features";
}

export function listedOracle(request) {
  var allowed = new Set(request.allowed_ids);
  return {
    limit: request.feature_count,
    allows: function (id) { return allowed.has(id); },
    required: function () { return request.required_ids; },
  };
}
