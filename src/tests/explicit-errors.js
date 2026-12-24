// Separate a refused or failed request from an answer that claims success.
// Only the first kind has an error budget. A successful status with the wrong
// content is a wrong answer, and no wrong answer is ever tolerated.

var MAX_REPORT_CHARACTERS = 65536;
var XML_PROLOG = /^(?:\s|<\?[\s\S]*?\?>|<!--[\s\S]*?-->|<!DOCTYPE[^>]*>)*/;
var XML_REPORT = /^<(?:[\w.-]+:)?(?:ServiceExceptionReport|ServiceException|ExceptionReport)[\s\/>]/;

function reportText(body) {
  if (typeof body === "string") {
    return body.length <= MAX_REPORT_CHARACTERS ? body : "";
  }
  if (!body || !(body.byteLength > 0) || body.byteLength > MAX_REPORT_CHARACTERS) {
    return "";
  }
  var characters = [];
  new Uint8Array(body).forEach(function (byte) {
    characters.push(String.fromCharCode(byte));
  });
  return characters.join("");
}

function isErrorObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isJsonReport(text) {
  var payload;
  try {
    payload = JSON.parse(text);
  } catch (_) {
    return false;
  }
  // An answer that carries results claims success, whatever else it holds.
  if (!isErrorObject(payload) || payload.features !== undefined || payload.results !== undefined) {
    return false;
  }
  return isErrorObject(payload.error) ||
    (Array.isArray(payload.exceptions) && payload.exceptions.length > 0) ||
    (typeof payload.code === "string" && typeof payload.description === "string") ||
    (typeof payload.title === "string" && Number.isInteger(payload.status) && payload.status >= 400);
}

export function isExceptionReport(body) {
  var text = reportText(body).replace(/^(?:\uFEFF|\u00EF\u00BB\u00BF)/, "").trim();
  return text[0] === "{" ? isJsonReport(text) : XML_REPORT.test(text.replace(XML_PROLOG, ""));
}

// k6 sets error_code when the transfer fails, also after a 200 status line.
export function isExplicitError(response) {
  return !response || response.status < 200 || response.status >= 300 ||
    Boolean(response.error_code) || isExceptionReport(response.body);
}
