import http from 'k6/http';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';
import { SharedArray } from 'k6/data';
import { validContentCrs, validateFeatureResponse } from './feature-validation.js';
import { bodyText, isExplicitError } from './explicit-errors.js';

const config = JSON.parse(open(__ENV.CAMPAIGN_INPUT));
// The v2 oracle can contain hundreds of thousands of vertices. Only materialize
// an expected response when this VU actually needs a semantic validation.
const sharedExpected = config.expected_file ? new SharedArray('feature-oracle', () => {
  const directory = __ENV.CAMPAIGN_INPUT.slice(0, __ENV.CAMPAIGN_INPUT.lastIndexOf('/') + 1);
  return JSON.parse(open(directory + config.expected_file));
}) : null;
const started = new Counter('feature_started');
const completed = new Counter('feature_completed');
const invalid = new Counter('feature_invalid');
const explicitErrors = new Counter('feature_explicit_error');
const wrongAnswers = new Counter('feature_wrong_answer');
const validatedFull = new Counter('feature_validated_full');
const latency = new Trend('feature_latency', true);
const httpDuration = new Trend('feature_http_req_duration', true);
const selected = config.scenario === 'mixed' ? config.mixed : [config.scenario];
const requests = Object.fromEntries(config.requests.map(r => [r.id, r]));
const validationSampleRate = Number.isInteger(config.validation_sample_rate) && config.validation_sample_rate > 0
  ? config.validation_sample_rate : 100;
const validationOffset = config.mixed_validation_offset || 0;
const compressionPolicy = String(config.compression || 'identity').toLowerCase();
const allowedEncodings = new Set(
  compressionPolicy === 'identity'
    ? ['identity', '']
    : ['identity', '', ...compressionPolicy.split(',').map(s => s.trim()).filter(Boolean)]
);
// The first member of an answer. A GeoJSON answer names its type there, and the type must match too.
const ANSWER_START = /^\{\s*(?:"type"\s*:\s*"[^"\\]*"|"(?!type")[^"\\]+"\s*:)/;
const requireExactCount = config.require_exact_count !== false;
const scenario = config.rate ? {
  executor: 'constant-arrival-rate', rate: config.rate, timeUnit: '1s',
  preAllocatedVUs: 100, maxVUs: 100,
} : {executor: 'constant-vus', vus: config.vus};
export const options = {
  ...(sharedExpected ? {setupTimeout: '150s'} : {}),
  scenarios: {feature: {...scenario, duration: config.duration + 's', gracefulStop: config.drain + 's'}},
  summaryTrendStats: ['min', 'med', 'p(95)', 'p(99)', 'max'],
  thresholds: {feature_wrong_answer: ['count==0']},
  systemTags: ['scenario', 'status'],
};

function headerValue(headers, name, absent = '') {
  if (!headers) return absent;
  if (headers[name] !== undefined) return String(headers[name]);
  const lower = name.toLowerCase();
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === lower) return String(headers[key]);
  }
  return absent;
}

function isJsonContentType(contentType) {
  const mediaType = contentType.split(';', 1)[0].trim().toLowerCase();
  return mediaType === 'application/geo+json' || mediaType === 'application/json';
}

// The preflight reads text and the timed windows read bytes. Both sizes must be UTF-8 bytes.
function utf8Length(text) {
  let bytes = text.length;
  for (const run of text.match(/[^\x00-\x7f]+/g) || []) {
    for (let i = 0; i < run.length; i++) {
      const unit = run.charCodeAt(i);
      const surrogate = unit >= 0xd800 && unit <= 0xdfff;
      bytes += unit < 0x800 || surrogate ? 1 : 2;
    }
  }
  return bytes;
}

function responseByteLength(response) {
  if (response.body && typeof response.body.byteLength === 'number') return response.body.byteLength;
  if (typeof response.body === 'string') return utf8Length(response.body);
  const contentLength = Number(headerValue(response.headers, 'Content-Length'));
  return Number.isFinite(contentLength) && contentLength > 0 ? contentLength : 0;
}

function shouldFullValidate(iteration) {
  if (validationSampleRate <= 1) return true;
  // One sample per block, rotating through the weighted mix. The previous
  // cycle + slot rule sampled just once in the first 919 requests at 1:100.
  if (validationSampleRate % selected.length === 0) {
    const block = Math.floor(iteration / validationSampleRate);
    return iteration % validationSampleRate === (block + validationOffset) % selected.length;
  }
  const cycle = Math.floor(iteration / selected.length);
  const slot = iteration % selected.length;
  return (cycle + slot) % validationSampleRate === 0;
}

function answerStart(body) {
  const start = bodyText(body, 256).match(ANSWER_START);
  return start ? start[0] : null;
}

// Only a sample of the responses is parsed. Every other response must have about the size, the
// first member and the closing brace of the answer that the preflight validated in full.
function unsampledFailure(body, bytes, validated) {
  if (bytes <= 0) return 'empty response body';
  if (bytes < Math.max(validated.bytes * 0.9 - 64, validated.bytes * 0.5)) return 'truncated response body';
  if (bytes > validated.bytes * 1.1 + 64) return 'oversized response body';
  if (bodyText(body, validated.start.length) !== validated.start) return 'unexpected start of the response body';
  return endsWithBrace(body) ? null : 'unfinished response body';
}

function endsWithBrace(body) {
  const tail = typeof body === 'string' ? body.slice(-16) : bodyText(body.slice(-16), 16);
  return /\}\s*$/.test(tail);
}

// validated describes the preflight answer. Without it, the response is validated in full.
function send(request, validated) {
  return http.get(request.url, {headers: {'Accept': 'application/geo+json, application/json',
    'Accept-Encoding': compressionPolicy}, timeout: '30s', responseType: validated ? 'binary' : 'text', redirects: 0});
}

function judge(response, request, validated) {
  let failure = response.status !== 200 ? 'HTTP ' + response.status : null;
  const encoding = headerValue(response.headers, 'Content-Encoding').toLowerCase();
  if (!allowedEncodings.has(encoding)) failure = failure || 'unexpected compression';
  const contentType = headerValue(response.headers, 'Content-Type');
  if ((config.protocol === 'ogc' || validated || contentType) && !isJsonContentType(contentType)) {
    failure = failure || 'unexpected content-type';
  }
  if (!failure && config.protocol === 'ogc') {
    // Content-Crs is optional here and describes the output even when bbox-crs differs.
    const crs = headerValue(response.headers, 'Content-Crs', null);
    if (crs !== null && !validContentCrs(crs, request.output_crs)) failure = 'wrong Content-Crs';
  }
  let payload;
  if (!failure && !validated) {
    try { payload = response.json(); } catch (_) { failure = 'malformed JSON'; }
    const expected = sharedExpected ? sharedExpected[request.expected_index] : request.expected;
    failure = failure || validateFeatureResponse(payload, expected, config.protocol, request.fields || config.fields,
      {outputCrs: request.output_crs, requireExactCount});
  } else if (!failure) {
    failure = unsampledFailure(response.body, responseByteLength(response), validated);
  }
  return {response, failure, payload};
}

function orderEvidence(request, payload) {
  const expected = sharedExpected ? sharedExpected[request.expected_index] : request.expected;
  const returnedIds = payload.features.map(f => f && f.attributes ? f.attributes.id : null);
  const position = new Map(returnedIds.map((id, index) => [id, index]));
  const features = [...expected.features].sort((a, b) => position.get(a.id) - position.get(b.id));
  return {returnedIds, failureIgnoringOrder: validateFeatureResponse(payload, {...expected, features},
    config.protocol, request.fields || config.fields, {outputCrs: request.output_crs, requireExactCount})};
}

export function setup() {
  const validated = {};
  const results = [...config.requests, ...(config.preflight_requests || [])].map(request => {
    const result = judge(send(request), request);
    validated[request.id] = {bytes: responseByteLength(result.response), start: answerStart(result.response.body)};
    if (!validated[request.id].start) result.failure = result.failure || 'no leading member to recognize later answers by';
    return {id: request.id, failure: result.failure,
      returned: result.payload && Array.isArray(result.payload.features) ? result.payload.features.length : undefined,
      expected: sharedExpected ? request.expected_count : request.expected && request.expected.features.length,
      // Distinguish an ignored sort from a different set of features. The check still fails.
      ...(config.protocol === 'gsr' && result.failure === 'wrong ID sequence' ? orderEvidence(request, result.payload) : {}),
      failureBody: result.failure ? String(result.response.body).slice(0, 500) : undefined,
      failureHeaders: result.failure ? {
        contentType: headerValue(result.response.headers, 'Content-Type').slice(0, 160),
        contentCrs: headerValue(result.response.headers, 'Content-Crs').slice(0, 160),
      } : undefined,
      countMetadata: result.payload && typeof result.payload.numberMatched,
      encoding: headerValue(result.response.headers, 'Content-Encoding') || 'identity'};
  });
  console.log('PREFLIGHT ' + JSON.stringify(results));
  if (results.some(r => r.failure)) throw new Error('Corpus validation failed');
  return {validated};
}

export default function (data) {
  const iteration = exec.scenario.iterationInTest;
  const request = requests[selected[iteration % selected.length]];
  const fullValidate = shouldFullValidate(iteration);
  // Executor progress uses Go time.Since (monotonic), unlike JS wall time.
  const begin = exec.scenario.progress;
  started.add(1, {phase: config.phase, request: request.id});
  const validated = fullValidate ? null : data.validated[request.id];
  const response = send(request, validated);
  const finish = exec.scenario.progress;
  const {failure} = judge(response, request, validated);
  const phase = finish < 1 ? config.phase : 'drain';
  const tags = {phase, request: request.id, valid: String(!failure)};
  completed.add(1, tags);
  invalid.add(failure ? 1 : 0, tags);
  const explicit = Boolean(failure) && isExplicitError(response);
  explicitErrors.add(explicit ? 1 : 0, tags);
  if (failure && !explicit) wrongAnswers.add(1, tags);
  if (fullValidate) validatedFull.add(1, tags);
  // Progress is capped at 1 during drain: record late counts, never a truncated latency.
  if (phase !== 'drain') {
    latency.add((finish - begin) * config.duration * 1000, tags);
    const serverMs = response.timings ? response.timings.duration : undefined;
    if (typeof serverMs === 'number' && Number.isFinite(serverMs) && serverMs >= 0) {
      httpDuration.add(serverMs, tags);
    }
  }
  if (failure && iteration < 3) console.error(failure);
}
