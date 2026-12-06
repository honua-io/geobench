// Dedicated ten-client, fixed-work replay. The expensive response oracle runs after each window.
import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import { join } from 'node:path';
import { performance } from 'node:perf_hooks';
import { setTimeout as delay } from 'node:timers/promises';
import { gzipSync, gunzipSync } from 'node:zlib';
import { validateFeatureResponse } from '../../../../src/tests/feature-validation.js';

const [origin, input, output, mode = 'marked', roundsText = '3', requestsText = '20', controlOrigin] = process.argv.slice(2);
const clients = 10;
const rounds = Number(roundsText);
const perClient = Number(requestsText);
if (!origin || !input || !output || !['marked', 'unmarked', 'paired'].includes(mode) || (mode === 'paired' && !controlOrigin) ||
    ![rounds, perClient].every(value => Number.isSafeInteger(value) && value > 0)) {
  throw new Error('usage: node replay.mjs http://localhost:PORT oracle.json[.gz] output marked|unmarked|paired [rounds] [requests-per-client] [unmodified-control-origin]');
}
const bytes = readFileSync(input);
const oracle = JSON.parse(input.endsWith('.gz') ? gunzipSync(bytes) : bytes);
const cases = ['bbox-small', 'bbox-medium'].map(name => {
  const entry = oracle.requests.find(test => test.id === name);
  if (!entry) throw new Error('missing oracle for ' + name);
  const { pathname, search } = new URL(entry.url);
  return { ...entry, path: pathname + search };
});
const agent = new http.Agent({ keepAlive: true, maxSockets: clients });
const drainUrl = new URL('/_geobench/ogc-stages', origin);
const arms = mode === 'paired'
  ? [{ name: 'marked', origin }, { name: 'unmarked', origin: controlOrigin }]
  : [{ name: mode, origin }];
mkdirSync(output, { recursive: true });
function request(url, id) {
  const headers = { Accept: 'application/geo+json, application/json', 'Accept-Encoding': 'identity' };
  if (id) headers['X-GeoBench-Stage'] = id;
  return new Promise(resolve => {
    const start = performance.now();
    const reply = http.get(url, { headers, agent }, response => {
      const chunks = [];
      response.on('data', chunk => chunks.push(chunk));
      response.on('error', failed);
      response.on('end', () => {
        const duration = performance.now() - start;
        resolve({ duration, body: Buffer.concat(chunks), status: response.statusCode,
          contentType: response.headers['content-type'], encoding: response.headers['content-encoding'] });
      });
    });
    reply.on('error', failed);
    reply.setTimeout(30_000, () => reply.destroy(new Error('request timed out')));
    function failed(error) { resolve({ duration: performance.now() - start, error: error.message }); }
  });
}

function check(response, entry) {
  if (response.error) return response.error;
  if (response.status !== 200) return 'HTTP ' + response.status;
  if (!/^application\/(geo\+)?json\b/i.test(response.contentType || '')) return 'wrong content type';
  if (response.encoding && response.encoding !== 'identity') return 'response encoded';
  try {
    const payload = JSON.parse(response.body);
    if (payload.numberReturned !== entry.expected.features.length) return 'wrong or missing numberReturned';
    return validateFeatureResponse(payload, entry.expected, 'ogc', entry.fields || oracle.fields,
      { requireExactCount: true, outputCrs: oracle.crs });
  } catch (error) { return error.message; }
}

async function readStages(rows) {
  const traces = new Map();
  let frequency = null;
  const ids = new Set(rows.map(row => row.id));
  for (let attempt = 0; attempt < 30; attempt++) {
    const reply = await request(drainUrl);
    if (reply.status !== 200) throw new Error('diagnostic drain failed: ' + (reply.error || reply.status));
    const [first, ...lines] = reply.body.toString().trim().split('\n');
    if (!Number.isSafeInteger(Number(first)) || Number(first) <= 0 || (frequency && frequency !== Number(first))) {
      throw new Error('invalid stopwatch frequency');
    }
    frequency = Number(first);
    for (const line of lines) {
      const [id, stage, rawTick] = line.trim().split(',');
      const tick = Number(rawTick);
      if (!ids.has(id) || !stage || !Number.isSafeInteger(tick)) throw new Error('unexpected stage row: ' + line);
      const trace = traces.get(id) || {};
      if (stage in trace) throw new Error('duplicate stage ' + stage + ' for ' + id);
      trace[stage] = tick;
      traces.set(id, trace);
    }
    if (traces.size === rows.length) break;
    await delay(30);
  }
  for (const row of rows) row.ticks = traces.get(row.id) || {};
  return frequency;
}

async function block(arm, entry, round, count) {
  const marked = arm.name === 'marked';
  const url = new URL(entry.path, arm.origin);
  const samples = [];
  const start = performance.now();
  await Promise.all(Array.from({ length: clients }, async (_, client) => {
    for (let seq = 0; seq < count; seq++) {
      const id = randomUUID().replaceAll('-', '');
      const result = await request(url, marked ? id : undefined);
      samples.push({ client, seq, id, ...result });
    }
  }));
  const elapsed = performance.now() - start;
  const frequency = marked ? await readStages(samples) : null;
  for (const row of samples) {
    const error = check(row, entry);
    if (error) row.error = error;
    row.bytes = row.body?.length || 0;
    delete row.body;
  }
  const record = { schema: 1, shape: entry.id, mode: arm.name, round, clients, perClient: count, elapsed, frequency, samples };
  const filename = join(output, [arm.name, round, entry.id].join('-') + '.json.gz');
  writeFileSync(filename, gzipSync(JSON.stringify(record), { level: 9 }), { flag: 'wx' });
  const failures = samples.filter(row => row.error || (marked && !row.ticks.exit));
  if (failures.length) throw new Error(filename + ' accumulated ' + failures.length + ' failures, first: ' + JSON.stringify(failures[0]));
  process.stdout.write(filename + ' ' + samples.length + ' verified\n');
}

try {
  if (arms.some(arm => arm.name === 'marked')) await readStages([]);
  for (const arm of arms) {
    for (const entry of cases) await block(arm, entry, 0, 5);
  }
  for (let round = 1; round <= rounds; round++) {
    const order = round % 2 ? cases : [...cases].reverse();
    const armOrder = round % 2 ? arms : [...arms].reverse();
    for (const arm of armOrder) {
      for (const entry of order) await block(arm, entry, round, perClient);
    }
  }
} finally { agent.destroy(); }
