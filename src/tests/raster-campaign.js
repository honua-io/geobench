// GeoBench: Oracle-validated WMS GetMap, WMS Reprojection, and WMS GetFeatureInfo campaign script.
// Emits the exact same monotonic metric contract as feature-campaign.js so
// feature_evidence.py summarizes and validates raster campaigns identically.

import http from 'k6/http';
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';
import { parsePngDimensions, toBytes } from './raster-helpers.js';
import { listedOracle, lookupFailure, lookupSignature, returnedIds } from './feature-lookup.js';
import { isExplicitError } from './explicit-errors.js';

const config = JSON.parse(open(__ENV.CAMPAIGN_INPUT));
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
  setupTimeout: '135s',
  scenarios: {feature: {...scenario, duration: config.duration + 's', gracefulStop: config.drain + 's'}},
  summaryTrendStats: ['min', 'med', 'p(95)', 'p(99)', 'max'],
  thresholds: {feature_wrong_answer: ['count==0']},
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
  if (request.operation === 'GetFeatureInfo') {
    // A WMS exception can arrive as HTTP 200. Check every small lookup body.
    const mediaType = contentType.split(';', 1)[0].trim();
    if (mediaType !== 'application/json' && mediaType !== 'application/geo+json') return 'unexpected content-type';
    if (!response.body) return 'empty response body';
    let parsed;
    try { parsed = response.json(); } catch (_) { return 'malformed JSON'; }
    if (!parsed || parsed.type !== 'FeatureCollection' || !Array.isArray(parsed.features)) {
      return 'missing feature collection';
    }
    if (parsed.error !== undefined || parsed.errors !== undefined ||
        parsed.exception !== undefined || parsed.exceptions !== undefined) {
      return 'WMS error response';
    }
    for (const feature of parsed.features) {
      if (!feature || feature.type !== 'Feature') return 'malformed feature';
    }
    return lookupFailure(lookupIds(response), listedOracle(request));
  }
  // GetMap / WMS Reprojection
  if (!contentType.includes('image/png')) return 'unexpected content-type';
  const bytes = toBytes(response.body);
  if (bytes.length <= 32) return 'empty or truncated PNG';
  if (fullValidate) {
    const dims = parsePngDimensions(bytes);
    if (!dims || dims.width !== request.width || dims.height !== request.height) return 'invalid PNG dimensions';
  }
  return null;
}

function lookupIds(response) {
  return returnedIds(response.json().features.map(feature => feature.properties));
}

function differsFromPreflight(response, request, preflight) {
  if (request.operation === 'GetFeatureInfo') {
    return lookupSignature(lookupIds(response), request.feature_count) !== preflight[request.id]
      && 'features differ from preflight';
  }
  return crypto.sha256(response.body, 'hex') !== preflight[request.id] && 'PNG differs from preflight';
}

function requestParams(request) {
  const isJson = request.operation === 'GetFeatureInfo';
  return {
    headers: {Accept: isJson ? 'application/json, application/geo+json' : 'image/png',
      'Accept-Encoding': compressionPolicy},
    timeout: '30s',
    responseType: isJson ? 'text' : 'binary',
    redirects: 0,
  };
}

function query(request, fullValidate, preflight) {
  const response = http.get(request.url, requestParams(request));
  let failure = validateRasterResponse(response, request, fullValidate);
  if (!failure && preflight) failure = differsFromPreflight(response, request, preflight) || null;
  return {response, failure};
}

// Both renderers get the same untimed traffic, once per fresh fixture. A JVM
// may switch rasterization paths after compilation. Keep every distinct PNG
// for independent pixel checks. Never adapt the baseline in a timed window.
function conditionRenderers(passes) {
  const maps = config.requests.filter(request => request.operation === 'GetMap');
  const batch = maps.map(request => ['GET', request.url, null, requestParams(request)]);
  const variants = maps.map(() => new Map());
  for (let round = 0; round < passes; round++) {
    const responses = http.batch(batch);
    if (responses.length !== maps.length) throw new Error('Incomplete renderer preparation');
    responses.forEach((response, i) => {
      const failure = validateRasterResponse(response, maps[i], true);
      if (failure) throw new Error('Renderer preparation: ' + failure);
      const sha256 = crypto.sha256(response.body, 'hex');
      if (!variants[i].has(sha256)) {
        if (variants[i].size >= 4) throw new Error('Unstable renderer during preparation');
        variants[i].set(sha256, {sha256, png: encoding.b64encode(response.body), count: 0});
      }
      variants[i].get(sha256).count++;
    });
  }
  const evidence = variants.map((v, i) => ({id: maps[i].id, variants: Array.from(v.values())}));
  console.log('RENDERER_PREPARATION ' + JSON.stringify(evidence));
}

export function setup() {
  if (config.renderer_passes) conditionRenderers(config.renderer_passes);
  const preflight = {};
  const results = config.requests.map(request => {
    const result = query(request, true);
    const evidence = {};
    if (request.operation === 'GetMap' && !result.failure) {
      const body = result.response.body;
      evidence.sha256 = crypto.sha256(body, 'hex');
      evidence.png = encoding.b64encode(body);
      preflight[request.id] = evidence.sha256;
    }
    if (request.operation === 'GetFeatureInfo' && !result.failure) {
      evidence.feature_ids = lookupIds(result.response);
      preflight[request.id] = lookupSignature(evidence.feature_ids, request.feature_count);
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
  return preflight;
}

export default function (preflight) {
  const iteration = exec.scenario.iterationInTest;
  const request = requests[selected[iteration % selected.length]];
  const fullValidate = shouldFullValidate(iteration);
  const begin = exec.scenario.progress;
  started.add(1, {phase: config.phase, request: request.id});
  const result = query(request, fullValidate, preflight || {});
  const finish = exec.scenario.progress;
  const phase = finish < 1 ? config.phase : 'drain';
  const tags = {phase, request: request.id, valid: String(!result.failure)};
  completed.add(1, tags);
  invalid.add(result.failure ? 1 : 0, tags);
  const explicit = Boolean(result.failure) && isExplicitError(result.response);
  explicitErrors.add(explicit ? 1 : 0, tags);
  if (result.failure && !explicit) wrongAnswers.add(1, tags);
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
