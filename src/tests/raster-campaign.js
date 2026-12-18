// GeoBench: Oracle-validated WMS GetMap, WMS Reprojection, and WMS GetFeatureInfo campaign script.
// Emits the exact same monotonic metric contract as feature-campaign.js so
// feature_evidence.py summarizes and validates raster campaigns identically.

import http from 'k6/http';
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';
import { parsePngDimensions, toBytes } from './raster-helpers.js';

const config = JSON.parse(open(__ENV.CAMPAIGN_INPUT));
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
const scenario = config.rate ? {
  executor: 'constant-arrival-rate', rate: config.rate, timeUnit: '1s',
  preAllocatedVUs: 100, maxVUs: 100,
} : {executor: 'constant-vus', vus: config.vus};

export const options = {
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

function shouldFullValidate(iteration) {
  if (validationSampleRate <= 1) return true;
  const cycle = Math.floor(iteration / selected.length);
  const slot = iteration % selected.length;
  return (cycle + slot) % validationSampleRate === 0;
}

function validateRasterResponse(response, request, fullValidate) {
  if (response.status !== 200) return 'HTTP ' + response.status;
  const encoding = headerValue(response.headers, 'Content-Encoding').toLowerCase();
  if (!allowedEncodings.has(encoding)) return 'unexpected compression';
  const contentType = headerValue(response.headers, 'Content-Type').toLowerCase();
  const bytes = toBytes(response.body);
  if (request.operation === 'GetFeatureInfo') {
    if (!contentType.includes('json')) return 'unexpected content-type';
    if (bytes.length <= 0) return 'empty response body';
    if (fullValidate) {
      let parsed;
      try { parsed = response.json(); } catch (_) { return 'malformed JSON'; }
      if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.features)) return 'missing features array';
    }
    return null;
  }
  // GetMap / WMS Reprojection
  if (!contentType.includes('image/png')) return 'unexpected content-type';
  if (bytes.length <= 32) return 'empty or truncated PNG';
  if (fullValidate) {
    const dims = parsePngDimensions(bytes);
    if (!dims || dims.width !== request.width || dims.height !== request.height) return 'invalid PNG dimensions';
  }
  return null;
}

function query(request, fullValidate, digests) {
  const isJson = request.operation === 'GetFeatureInfo';
  const response = http.get(request.url, {
    headers: {Accept: isJson ? 'application/json, application/geo+json' : 'image/png',
      'Accept-Encoding': compressionPolicy},
    timeout: '30s',
    responseType: isJson && fullValidate ? 'text' : 'binary',
    redirects: 0,
  });
  let failure = validateRasterResponse(response, request, fullValidate);
  if (!failure && !isJson && digests && crypto.sha256(response.body, 'hex') !== digests[request.id]) {
    failure = 'PNG differs from preflight';
  }
  return {response, failure};
}

export function setup() {
  const digests = {};
  const results = config.requests.map(request => {
    const result = query(request, true);
    const evidence = {};
    if (request.operation === 'GetMap' && !result.failure) {
      const body = result.response.body;
      evidence.sha256 = crypto.sha256(body, 'hex');
      evidence.png = encoding.b64encode(body);
      digests[request.id] = evidence.sha256;
    }
    return {
      ...evidence,
      id: request.id,
      operation: request.operation,
      crs: request.crs,
      failure: result.failure,
      encoding: headerValue(result.response.headers, 'Content-Encoding') || 'identity',
      contentType: headerValue(result.response.headers, 'Content-Type').split(';')[0].trim().toLowerCase(),
    };
  });
  console.log('PREFLIGHT ' + JSON.stringify(results));
  if (results.some(r => r.failure)) throw new Error('Raster corpus validation failed');
  return digests;
}

export default function (digests) {
  const iteration = exec.scenario.iterationInTest;
  const request = requests[selected[iteration % selected.length]];
  const fullValidate = shouldFullValidate(iteration);
  const begin = exec.scenario.progress;
  started.add(1, {phase: config.phase, request: request.id});
  const result = query(request, fullValidate, digests || {});
  const finish = exec.scenario.progress;
  const phase = finish < 1 ? config.phase : 'drain';
  const tags = {phase, request: request.id, valid: String(!result.failure)};
  completed.add(1, tags);
  invalid.add(result.failure ? 1 : 0, tags);
  if (fullValidate) validatedFull.add(1, tags);
  if (phase !== 'drain') {
    latency.add((finish - begin) * config.duration * 1000, tags);
    const serverMs = result.response && result.response.timings ? result.response.timings.duration : undefined;
    if (typeof serverMs === 'number' && Number.isFinite(serverMs) && serverMs >= 0) {
      httpDuration.add(serverMs, tags);
    }
  }
  if (result.failure && iteration < 3) console.error(result.failure);
}
