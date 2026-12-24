// Checks the features a map lookup returned against the pinned fixture.
//
// A lookup searches three pixels around its position, on both servers. Each
// product rounds the position and the edge of that search its own way, so an
// oracle names the features no rounding can miss (required) and those no
// rounding can add (allowed). Neither server is compared with the other's pick.

var FEATURE_NAME = /^feature_([1-9][0-9]*)$/;

function fixtureId(properties) {
  var match = FEATURE_NAME.exec(String((properties || {}).feature_name));
  return match ? Number(match[1]) : null;
}

export function returnedIds(propertyRows) {
  return propertyRows.map(fixtureId).sort(function (a, b) { return a - b; });
}

// oracle: {limit, requiredCount, isRequired(id), isAllowed(id)}
export function lookupFailure(ids, oracle) {
  if (ids.indexOf(null) !== -1) return "feature without a fixture name";
  if (new Set(ids).size !== ids.length) return "repeated feature";
  if (ids.length > oracle.limit) return "more features than requested";
  if (!ids.every(oracle.isAllowed)) return "feature outside the lookup position";
  if (ids.length < oracle.limit && ids.filter(oracle.isRequired).length !== oracle.requiredCount) {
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
  var required = new Set(request.required_ids);
  var allowed = new Set(request.allowed_ids);
  return {
    limit: request.feature_count,
    requiredCount: required.size,
    isRequired: function (id) { return required.has(id); },
    isAllowed: function (id) { return allowed.has(id); },
  };
}
