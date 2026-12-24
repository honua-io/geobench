// Separate a refused or failed request from an answer that claims success.
// Only the first kind has an error budget. A successful status with the wrong
// content is a wrong answer, and no wrong answer is ever tolerated.

// Enough to pass an XML prolog. The start of a body decides whether it can be a report.
var REPORT_START_CHARACTERS = 65536;
var DECODED_BYTES = 8192;
var DECOMPRESSION_FAILED = 1701;
var XML_PROLOG = /^(?:\s|<\?[\s\S]*?\?>|<!--[\s\S]*?-->|<!DOCTYPE[^>]*>)*/;
var XML_REPORT_ROOT = /^<((?:[\w.-]+:)?(?:ServiceExceptionReport|ExceptionReport))[\s>]/;

function isText(value) {
  return typeof value === "string" && value.length > 0;
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Each shape lists every member that its report can have. A body with any other
// member also carries an answer, so it is not a report.
var JSON_REPORTS = [
  { // GeoServices REST error object
    members: ["error"],
    matches: function (body) {
      return isObject(body.error) && (Number.isInteger(body.error.code) || isText(body.error.message));
    },
  },
  { // OGC API exception
    members: ["code", "description"],
    matches: function (body) {
      return isText(body.code) || (Number.isInteger(body.code) && isText(body.description));
    },
  },
  { // HTTP problem document, RFC 7807 and RFC 9457. Every member is optional.
    members: ["type", "title", "status", "detail", "instance"],
    matches: function (body) {
      return (isText(body.title) || isText(body.detail)) &&
        (body.status === undefined || (Number.isInteger(body.status) && body.status >= 400 && body.status < 600));
    },
  },
  { // OWS exception report in JSON
    members: ["version", "exceptions"],
    matches: function (body) {
      return Array.isArray(body.exceptions) && body.exceptions.length > 0 && body.exceptions.every(isObject);
    },
  },
];

export function bodyText(body, limit) {
  if (typeof body === "string") return body.slice(0, limit);
  if (!body || !(body.byteLength > 0)) return "";
  var bytes = new Uint8Array(body, 0, Math.min(body.byteLength, limit));
  var parts = [];
  for (var start = 0; start < bytes.length; start += DECODED_BYTES) {
    parts.push(String.fromCharCode.apply(null, bytes.subarray(start, start + DECODED_BYTES)));
  }
  return parts.join("");
}

function withoutByteOrderMark(text) {
  return text.replace(/^(?:\uFEFF|\u00EF\u00BB\u00BF)/, "").trim();
}

function isJsonReport(text) {
  var body;
  try {
    body = JSON.parse(text);
  } catch (_) {
    return false;
  }
  return isObject(body) && JSON_REPORTS.some(function (shape) {
    return shape.matches(body) && Object.keys(body).every(function (name) { return shape.members.indexOf(name) >= 0; });
  });
}

// The report must be the root element, and the document must end with it.
function isXmlReport(text) {
  var document = text.replace(XML_PROLOG, "");
  var root = document.match(XML_REPORT_ROOT);
  if (!root) return false;
  var closing = document.indexOf("</" + root[1]);
  return closing > 0 && /^<\/[^<>]*>\s*$/.test(document.slice(closing));
}

// A report can carry a long stack trace, so its size does not matter. Only a body
// that starts like a report is read in full.
export function isExceptionReport(body) {
  var start = withoutByteOrderMark(bodyText(body, REPORT_START_CHARACTERS));
  var isJson = start[0] === "{";
  if (!isJson && !XML_REPORT_ROOT.test(start.replace(XML_PROLOG, ""))) return false;
  var text = withoutByteOrderMark(bodyText(body, Infinity));
  return isJson ? isJsonReport(text) : isXmlReport(text);
}

// k6 sets error_code when a transfer fails, also after a 200 status line. A body
// that arrived but cannot be decompressed is an answer with the wrong content.
export function isExplicitError(response) {
  if (!response) return true;
  if (response.error_code === DECOMPRESSION_FAILED) return false;
  return response.status < 200 || response.status >= 300 || Boolean(response.error_code) ||
    isExceptionReport(response.body);
}
