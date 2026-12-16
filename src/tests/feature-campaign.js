import http from 'k6/http';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';
import { SharedArray } from 'k6/data';
import { validateFeatureResponse } from './feature-validation.js';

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
const validatedFull = new Counter('feature_validated_full');
const latency = new Trend('feature_latency', true);
const httpDuration = new Trend('feature_http_req_duration', true);
const selected = config.scenario === 'mixed' ? config.mixed : [config.scenario];
const requests = Object.fromEntries(config.requests.map(r => [r.id, r]));
const validationSampleRate = Number.isInteger(config.validation_sample_rate) && config.validation_sample_rate > 0
  ? config.validation_sample_rate : 100;
const compressionPolicy = String(config.compression || 'identity').toLowerCase();
const allowedEncodings = new Set(
  compressionPolicy === 'identity'
    ? ['identity', '']
    : ['identity', '', ...compressionPolicy.split(',').map(s => s.trim()).filter(Boolean)]
);
const requireExactCount = config.require_exact_count !== false;
const scenario = config.rate ? {
  executor: 'constant-arrival-rate', rate: config.rate, timeUnit: '1s',
  preAllocatedVUs: 100, maxVUs: 100,
} : {executor: 'constant-vus', vus: config.vus};
export const options = {
  ...(sharedExpected ? {setupTimeout: '150s'} : {}),
  scenarios: {feature: {...scenario, duration: config.duration + 's', gracefulStop: config.drain + 's'}},
  summaryTrendStats: ['min', 'med', 'p(95)', 'p(99)', 'max'],
  thresholds: {feature_invalid: ['count==0']},
  systemTags: ['scenario', 'status'],
};

function headerValue(headers, name) {
  if (!headers) return '';
  if (headers[name] !== undefined) return String(headers[name]);
  const lower = name.toLowerCase();
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === lower) return String(headers[key]);
  }
  return '';
}

function isJsonContentType(contentType) {
  const normalized = contentType.toLowerCase();
  return normalized.includes('application/geo+json') || normalized.includes('application/json');
}

function responseByteLength(response) {
  if (response.body && typeof response.body.byteLength === 'number') return response.body.byteLength;
  if (typeof response.body === 'string') return response.body.length;
  const contentLength = Number(headerValue(response.headers, 'Content-Length'));
  return Number.isFinite(contentLength) && contentLength > 0 ? contentLength : 0;
}

function shouldFullValidate(iteration) {
  if (validationSampleRate <= 1) return true;
  // One sample per block, rotating through the weighted mix. The previous
  // cycle + slot rule sampled just once in the first 919 requests at 1:100.
  if (validationSampleRate % selected.length === 0) {
    const block = Math.floor(iteration / validationSampleRate);
    return iteration % validationSampleRate === block % selected.length;
  }
  const cycle = Math.floor(iteration / selected.length);
  const slot = iteration % selected.length;
  return (cycle + slot) % validationSampleRate === 0;
}

function query(request, fullValidate, expectedBytes) {
  const response = http.get(request.url, {headers: {'Accept': 'application/geo+json, application/json',
    'Accept-Encoding': compressionPolicy}, timeout: '30s', responseType: fullValidate ? 'text' : 'binary', redirects: 0});
  let failure = response.status !== 200 ? 'HTTP ' + response.status : null;
  const encoding = headerValue(response.headers, 'Content-Encoding').toLowerCase();
  if (!allowedEncodings.has(encoding)) failure = failure || 'unexpected compression';
  const contentType = headerValue(response.headers, 'Content-Type');
  let payload;
  const bytes = responseByteLength(response);
  const requestFields = request.fields || config.fields;
  if (fullValidate) {
    if (contentType && !isJsonContentType(contentType)) failure = failure || 'unexpected content-type';
    if (!failure) {
      try { payload = response.json(); } catch (_) { failure = 'malformed JSON'; }
      const expected = sharedExpected ? sharedExpected[request.expected_index] : request.expected;
      failure = failure || validateFeatureResponse(payload, expected, config.protocol, requestFields,
        {outputCrs: request.output_crs, requireExactCount});
    }
  } else if (!failure) {
    if (!isJsonContentType(contentType)) failure = 'unexpected content-type';
    else if (bytes <= 0) failure = 'empty response body';
    else if (expectedBytes > 0 && bytes < Math.max(2, Math.floor(expectedBytes * 0.9) - 64)) failure = 'truncated response body';
  }
  return {response, failure, payload, bytes};
}

export function setup() {
  const bytes = {};
  const results = [...config.requests, ...(config.preflight_requests || [])].map(request => {
    const result = query(request, true, 0);
    bytes[request.id] = result.bytes;
    return {id: request.id, failure: result.failure,
      returned: result.payload && Array.isArray(result.payload.features) ? result.payload.features.length : undefined,
      expected: sharedExpected ? request.expected_count : request.expected && request.expected.features.length,
      failureBody: result.failure ? String(result.response.body).slice(0, 500) : undefined,
      countMetadata: result.payload && typeof result.payload.numberMatched,
      encoding: headerValue(result.response.headers, 'Content-Encoding') || 'identity'};
  });
  console.log('PREFLIGHT ' + JSON.stringify(results));
  if (results.some(r => r.failure)) throw new Error('Corpus validation failed');
  return {bytes};
}

export default function () {
  const data = arguments[0];
  const iteration = exec.scenario.iterationInTest;
  const request = requests[selected[iteration % selected.length]];
  const fullValidate = shouldFullValidate(iteration);
  const expectedBytes = data && data.bytes ? (data.bytes[request.id] || 0) : 0;
  // Executor progress uses Go time.Since (monotonic), unlike JS wall time.
  const begin = exec.scenario.progress;
  started.add(1, {phase: config.phase, request: request.id});
  const result = query(request, fullValidate, expectedBytes);
  const finish = exec.scenario.progress;
  const phase = finish < 1 ? config.phase : 'drain';
  const tags = {phase, request: request.id, valid: String(!result.failure)};
  completed.add(1, tags);
  invalid.add(result.failure ? 1 : 0, tags);
  if (fullValidate) validatedFull.add(1, tags);
  // Progress is capped at 1 during drain: record late counts, never a truncated latency.
  if (phase !== 'drain') {
    latency.add((finish - begin) * config.duration * 1000, tags);
    const serverMs = result.response && result.response.timings ? result.response.timings.duration : undefined;
    if (typeof serverMs === 'number' && Number.isFinite(serverMs) && serverMs >= 0) {
      httpDuration.add(serverMs, tags);
    }
  }
  if (result.failure && iteration < 3) console.error(result.failure);
}
