import base64
import copy
import gzip
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from feature_contract import (
    fingerprint,
    immutable_image,
    oracle,
    request_url,
    requires_exact_count,
    validate_plugin_jars,
)
from feature_evidence import calibration_failures, calibration_sample_failures, report
from feature_runtime import LABEL, cleanup, owned_ids
from feature_samples import artifact_matches, distribution, summarize
from geoserver_logging import expected_logging


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ContainerLogTests(unittest.TestCase):
    def setUp(self):
        self.runner = load('run-feature-campaign')
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'arm'
        self.attempt = {'server': 'honua', 'id': 'arm'}
        self.resources = {'container': ['honua', 'postgis-honua', 'k6']}
        self.cleanup = Mock()
        self.output = b' \r\n\x00\xffdata\r\n '
        self.processes = []

    def execute(self, *, exit_code=0, read_error=None, prior_error=None, reuse=False, save=None):
        runner = self.runner
        manifest = {'owner': 'owned', 'protocol': 'wms', 'corpus': {'requests': [{'id': 'map'}]},
                    'images': {}, 'snapshot_sha256': {}, 'reuse_fixture': reuse, 'binding': 'snapshot',
                    'effective_compose': {'honua': {'services': {}}}, 'host_identity': {'docker_engine': 'a'}}
        compose = {'services': {'k6': {'volumes': []}, 'honua': {'environment': {}}}}
        summary = {'failures': [], 'samples': 1, 'max_database_pressure': {'source_sessions': 0, 'source_active': 0}}
        observer = MagicMock()
        observer.return_value.__enter__.return_value.summary.return_value = summary

        trace_log = []

        def command(*args, **kwargs):
            if args[:2] == ('docker', 'logs') and '--since' in args:
                return ''.join(trace_log)
            if args[:2] == ('docker', 'logs'):
                if exit_code:
                    raise subprocess.CalledProcessError(exit_code, args)
                return 'text'
            if end := re.search(r"'(geobench trace end \w+)'", args[-1]):
                trace_log.append(f'LOG:  {end[1]}\n')
            return args[-1]

        def popen(args, *, stdout, stderr):
            self.assertEqual(['docker', 'logs'], list(args[:2]))
            self.assertEqual((subprocess.PIPE, subprocess.STDOUT), (stdout, stderr))
            process = MagicMock(args=args)
            process.__enter__.return_value = process
            process.wait.return_value = exit_code if args[-1] == 'honua' else 0
            chunks = iter([self.output[:3], self.output[3:], b''])

            def read(size=-1):
                self.assertTrue(0 < size <= 1024 * 1024)
                self.assertFalse((self.path / (args[-1] + '-container.log')).exists())
                if args[-1] == 'honua' and read_error:
                    raise read_error
                return next(chunks)

            process.stdout.read.side_effect = read
            self.processes.append(process)
            return process

        with (patch.multiple(runner, make_compose=Mock(return_value=compose), wait_ready=Mock(),
                             record_resources=Mock(return_value=self.resources), cleanup=self.cleanup,
                             command=command, runtime_receipt=Mock(return_value={'docker_engine': 'a'}, side_effect=prior_error),
                             inspect=Mock(return_value={'NetworkSettings': {'Ports': {'8080/tcp': [{'HostPort': '1'}]}}}),
                             prepare_statistics=Mock(), sql=Mock(return_value={}), validate_database=Mock(),
                             request_url=Mock(return_value='http://example.test'), run_k6=Mock(return_value=(None, [])),
                             validate_source_trace=Mock(return_value={}), Observer=observer),
              patch.object(subprocess, 'run'), patch.object(subprocess, 'Popen', side_effect=popen)):
            runner.execute_attempt(self.root, manifest, self.attempt, save or Mock(), Mock(return_value=summary))
        return manifest

    def test_container_log_binary_stream_and_hash_are_bounded(self):
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('whole-file read')):
            self.execute()
        self.assertEqual('passed', self.attempt['status'])
        self.assertEqual(2, len(self.processes))
        for service in ('honua', 'postgis-honua'):
            log = self.path / (service + '-container.log')
            self.assertEqual(self.output, log.read_bytes())
            self.assertEqual(hashlib.sha256(self.output).hexdigest(), self.attempt['artifact_sha256']['arm/' + log.name])
        self.assertFalse(list(self.path.glob('*.tmp')))
        self.cleanup.assert_called_once_with('owned-arm', self.resources)

    def test_container_log_failed_docker_keeps_diagnostics_and_disallows_reuse(self):
        manifest = self.execute(exit_code=9, reuse=True)
        self.assertEqual('failed', self.attempt['status'])
        self.assertIn('9', self.attempt['container_log_errors']['honua'])
        self.assertFalse((self.path / 'honua-container.log').exists())
        self.assertEqual(self.output, (self.path / 'honua-container.log.partial').read_bytes())
        self.assertIn('arm/honua-container.log.partial', self.attempt['artifact_sha256'])
        self.assertEqual(self.output, (self.path / 'postgis-honua-container.log').read_bytes())
        self.assertFalse(manifest['fixtures'])
        self.cleanup.assert_called_once_with('owned-fixture-honua', self.resources)

    def test_container_log_io_failure_preserves_earlier_error_and_cleans_up(self):
        self.execute(read_error=OSError('stream interrupted'), prior_error=ValueError('bad runtime'))
        self.assertEqual('bad runtime', self.attempt['error'])
        self.assertIn('stream interrupted', self.attempt['container_log_errors']['honua'])
        self.assertFalse((self.path / 'honua-container.log').exists())
        self.assertTrue(self.attempt['cleaned'])
        self.cleanup.assert_called_once_with('owned-arm', self.resources)

    def test_container_log_cleanup_runs_even_if_failure_receipt_cannot_be_saved(self):
        def save():
            if self.attempt.get('container_log_errors'):
                raise OSError('disk full')

        with self.assertRaisesRegex(OSError, 'disk full'):
            self.execute(exit_code=1, save=save)
        self.cleanup.assert_called_once_with('owned-arm', self.resources)


class GsrDiagnosticLoggingTests(unittest.TestCase):
    def execute(self, readbacks):
        runner = load('run-feature-campaign')
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        attempt = {'server': 'geoserver', 'id': 'arm'}
        resources = {'container': ['geoserver', 'postgis-geoserver', 'k6']}
        manifest = {'owner': 'owned', 'protocol': 'gsr', 'corpus': {'requests': [{'id': 'page'}]},
                    'images': {'geoserver': {'reference': 'image'}}, 'snapshot_sha256': {},
                    'effective_compose': {'geoserver': {'services': {}}}, 'host_identity': {'docker_engine': 'a'}}
        compose = {'services': {'k6': {'volumes': []}, 'geoserver': {'environment': {}}}}
        logging = Mock(side_effect=readbacks)
        cleanup = Mock()
        preflight = Mock(side_effect=ValueError('semantic failure'))
        with (patch.multiple(runner, make_compose=Mock(return_value=compose), wait_ready=Mock(),
                             record_resources=Mock(return_value=resources), cleanup=cleanup,
                             command=Mock(return_value='id'), runtime_receipt=Mock(return_value={'docker_engine': 'a'}),
                             inspect=Mock(return_value={'NetworkSettings': {'Ports': {'8080/tcp': [{'HostPort': '1'}]}}}),
                             runtime_jars=Mock(return_value=[]), validate_plugin_jars=Mock(return_value={}),
                             geoserver_store=Mock(return_value={}), geoserver_logging=logging,
                             prepare_statistics=Mock(), sql=Mock(return_value={}), validate_database=Mock(),
                             oracle=Mock(return_value={'limit': 100, 'requests': [{'id': 'page'}]}),
                             request_url=Mock(return_value='http://example.test'), run_k6=preflight,
                             capture_container_log=Mock()), patch.object(subprocess, 'run')):
            runner.execute_attempt(root, manifest, attempt, Mock())
        self.assertEqual('failed', attempt['status'])
        self.assertEqual(len(readbacks), logging.call_count)
        self.assertTrue(attempt['cleaned'])
        cleanup.assert_called_once_with('owned-arm', resources)
        return root, attempt, preflight

    def test_failed_preflight_seals_both_logging_readbacks(self):
        root, attempt, preflight = self.execute([expected_logging(), expected_logging()])
        preflight.assert_called_once()
        self.assertEqual('semantic failure', attempt['error'])
        self.assertEqual([], attempt['fairness_failures'])
        for when in ('before', 'after'):
            name = f'arm/geoserver-logging-{when}.json'
            data = (root / name).read_bytes()
            self.assertEqual(expected_logging(), json.loads(data))
            self.assertEqual(hashlib.sha256(data).hexdigest(), attempt['artifact_sha256'][name])

    def test_unavailable_readback_preserves_preflight_failure(self):
        _, attempt, preflight = self.execute([expected_logging(), ValueError('unavailable')])
        preflight.assert_called_once()
        self.assertEqual('semantic failure', attempt['error'])
        self.assertNotIn('arm/geoserver-logging-after.json', attempt['artifact_sha256'])
        self.assertIn('unavailable', ' '.join(attempt['fairness_failures']))

    def test_failed_initial_readback_is_never_retried(self):
        _, attempt, preflight = self.execute([ValueError('wrong profile')])
        preflight.assert_not_called()
        self.assertEqual('wrong profile', attempt['error'])
        self.assertNotIn('arm/geoserver-logging-after.json', attempt['artifact_sha256'])


class FeatureCampaignTests(unittest.TestCase):
    def test_wms_feature_info_checks_the_features_of_every_response(self):
        subprocess.run(['node', '--input-type=module', '-e', r'''
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const source = fs.readFileSync('src/tests/raster-campaign.js', 'utf8')
 .replace(/^import .*;$/gm, '').replace('export default function (preflight)', 'function iterate(preflight)')
 .replaceAll('export function ', 'function ').replaceAll('export const ', 'const ')
 + fs.readFileSync('src/tests/feature-lookup.js', 'utf8').replaceAll('export function ', 'function ')
 + fs.readFileSync('src/tests/explicit-errors.js', 'utf8').replaceAll('export function ', 'function ');
const request = {id:'wms-getfeatureinfo-small', operation:'GetFeatureInfo', url:'http://test',
 feature_count:3, required_ids:[7], allowed_ids:[5,7,9,11]};
const config = {scenario:request.id, requests:[request], duration:1, phase:'measurement', vus:1, validation_sample_rate:100};
const exec = {scenario:{progress:0.5,iterationInTest:0}};
const metrics = new Map();
class Metric {
 constructor(name) {this.name=name;}
 add(value,tags) {metrics.set(this.name,{value,tags});}
}
const json = 'application/json';
const empty = {type:'FeatureCollection',features:[]};
const hit = (...ids) => ({...empty, features: ids.map(id => ({type:'Feature',geometry:null,
 properties:{feature_name:'feature_' + id,error:'attribute'}}))});
let body = JSON.stringify(hit(7)), mime = json;
const context = {exec, __ENV:{CAMPAIGN_INPUT:'input'}, open:()=>JSON.stringify(config), Counter:Metric, Trend:Metric,
 console:{log(){},error(){}}, http:{get:(_,opts)=>{
  assert.equal(opts.responseType,'text');
  assert.equal(opts.redirects,0);
  assert.equal(opts.headers['Accept-Encoding'],'identity');
  return {status:200,headers:{'content-type':mime},body,json:()=>JSON.parse(body)};
 }}};
vm.runInNewContext(source, context);
let preflight = context.setup();
for (const [valid,contentType,payload] of [
 [true,json,hit(7)], [true,json,hit(9,7)], [true,json,hit(5,9,11)],
 [true,'Application/Geo+JSON; charset=UTF-8',hit(7)],
 [false,json,empty], [false,json,hit(5)], [false,json,hit(7,8)], [false,json,hit(7,7)], [false,json,hit(5,7,9,11)],
 [false,json,{...empty,features:[{type:'Feature',properties:{}}]}],
 [false,json,hit('7x')],
 [false,'text/xml','<ServiceExceptionReport/>'],
 [false,'text/plain; note=application/json',empty],
 [false,json,'<ServiceExceptionReport/>'], [false,json,''], [false,json,'{"features":'],
 [false,json,{error:{code:503}}], [false,json,{exceptions:[{text:'busy'}]}],
 [false,json,{...empty,error:null}], [false,json,{...empty,errors:['busy']}],
 [false,json,{...empty,exception:'busy'}], [false,json,{...empty,exceptions:[{text:'busy'}]}],
 [false,json,{...empty,type:'ExceptionReport'}], [false,json,{...empty,features:{}}],
 [false,json,{...empty,features:[null]}], [false,json,{...empty,features:[{error:'busy'}]}],
]) {
 mime = contentType;
 body = typeof payload === 'string' ? payload : JSON.stringify(payload);
 if (valid) preflight = context.setup();
 else assert.throws(()=>context.setup(), /Raster corpus validation failed/);
 for (const iteration of [0,1]) {
  exec.scenario.iterationInTest = iteration;
  metrics.clear();
  context.iterate(preflight);
  assert.equal(metrics.get('feature_invalid').value, valid ? 0 : 1, body);
  assert.equal(metrics.get('feature_completed').tags.valid,String(valid),body);
  assert.equal(metrics.has('feature_wrong_answer'),!valid&&!metrics.get('feature_explicit_error').value,body);
  assert.equal(metrics.has('feature_validated_full'),iteration===0);
 }
}
mime = json;
for (const [recorded, timed, valid] of [[[7],[7],true], [[7],[7,9],false], [[7,9],[7],false],
 [[5,9,11],[5,7,9],true], [[5,9,11],[7],false]]) {
 body = JSON.stringify(hit(...recorded));
 preflight = context.setup();
 body = JSON.stringify(hit(...timed));
 context.iterate(preflight);
 assert.equal(metrics.get('feature_invalid').value, valid ? 0 : 1, body);
}
'''], cwd=ROOT, check=True)

    def test_wms_response_contract_retains_semantics_across_png_encoders(self):
        import base64
        from io import BytesIO

        from PIL import Image
        runner = load('run-feature-campaign')
        image = Image.new('RGBA', (16, 16), (29, 60, 255, 255))
        semantic = dict(id='world', operation='GetMap', crs='EPSG:4326',
                        contentType='image/png', encoding='identity')
        receipts = []
        for compression in (0, 9):
            stream = BytesIO()
            image.save(stream, format='PNG', compress_level=compression)
            data = stream.getvalue()
            receipts.append(dict(semantic, failure=None, png=base64.b64encode(data).decode(),
                                 sha256=hashlib.sha256(data).hexdigest()))
        for row in receipts:
            self.assertEqual(runner.response_contract('wms', [row]), [semantic])
            self.assertEqual(runner.response_contract('ogc', [row])[0]['sha256'], row['sha256'])
        self.assertNotEqual(receipts[0]['png'], receipts[1]['png'])
        self.assertNotEqual(receipts[0]['sha256'], receipts[1]['sha256'])
        changed = dict(receipts[0], crs='EPSG:3857')
        self.assertNotEqual(runner.response_contract('wms', [changed]), [semantic])

    def test_gsr_page_capture_preserves_input_and_response_for_independent_count(self):
        runner = load('run-feature-campaign')
        url = 'http://example.test/FeatureServer/1/query?resultRecordCount=100'
        config = {'requests': [{'url': url}]}
        response = Mock(status=200, headers={})
        response.geturl.return_value = url
        response.read.side_effect = [b'{"features":', b'[]}', b'']
        with tempfile.TemporaryDirectory() as temp, patch('urllib.request.OpenerDirector.open') as opened:
            directory = Path(temp)
            opened.return_value.__enter__.return_value = response
            runner.capture_gsr_page(directory, config)
            self.assertEqual(opened.call_args.args[0].get_header('Accept'), 'application/geo+json, application/json')
            self.assertEqual(opened.call_args.args[0].get_header('Accept-encoding'), 'identity')
            self.assertEqual(json.loads((directory / 'preflight-input.json').read_text()), config)
            data = (directory / 'gsr-page.body').read_bytes()
            self.assertEqual(data, b'{"features":[]}')
            receipt = json.loads((directory / 'gsr-page.json').read_text())
            self.assertEqual(receipt['url'], url)
            self.assertEqual(receipt['encoding'], 'identity')
            self.assertEqual(receipt['status'], 200)
            self.assertEqual(receipt['bytes'], len(data))

    def test_gsr_page_capture_rejects_redirect_without_requesting_another_url(self):
        runner = load('run-feature-campaign')
        config = {'requests': [{'url': 'http://example.test/FeatureServer/1/query'}]}
        with tempfile.TemporaryDirectory() as temp, patch('urllib.request.HTTPHandler.http_open') as opened:
            directory = Path(temp)
            response = Mock(code=302, msg='Found')
            response.info.return_value = {'location': '/other'}
            opened.return_value = response
            with self.assertRaises(HTTPError) as caught:
                runner.capture_gsr_page(directory, config)
            self.assertEqual(caught.exception.code, 302)
            opened.assert_called_once()
            self.assertFalse((directory / 'gsr-page.json').exists())

    def test_gsr_oversized_page_stops_before_k6_with_complete_receipt(self):
        runner = load('run-feature-campaign')
        self.assertEqual(runner.GSR_K6_MAX_BYTES, 32 * 1024**2)
        url = 'http://example.test/FeatureServer/1/query?resultRecordCount=100'
        config = {'requests': [{'url': url}]}
        response = Mock(status=200, headers={})
        response.geturl.return_value = url
        body = b'{"features":[{},{}]}'
        response.read.side_effect = [body[:-1], body[-1:], b'']
        with tempfile.TemporaryDirectory() as temp, patch('urllib.request.OpenerDirector.open') as opened:
            directory = Path(temp)
            opened.return_value.__enter__.return_value = response
            with patch.object(runner, 'GSR_K6_MAX_BYTES', len(body) - 1):
                with self.assertRaisesRegex(ValueError, 'offline validation before k6'):
                    runner.capture_gsr_page(directory, config)
            self.assertEqual((directory / 'gsr-page.body').read_bytes(), body)
            self.assertEqual(json.loads((directory / 'gsr-page.json').read_text())['bytes'], len(body))

    def test_gsr_truncated_page_cannot_receive_a_completion_receipt(self):
        runner = load('run-feature-campaign')
        config = {'requests': [{'url': 'http://example.test/FeatureServer/1/query'}]}
        with tempfile.TemporaryDirectory() as temp, patch('urllib.request.OpenerDirector.open') as opened:
            directory = Path(temp)
            response = opened.return_value.__enter__.return_value
            response.read.side_effect = [b'{"features":', b'[]}', b'']
            with patch.object(runner, 'GSR_CAPTURE_MAX_BYTES', 12):
                with self.assertRaisesRegex(ValueError, 'diagnostic capture exceeded'):
                    runner.capture_gsr_page(directory, config)
            self.assertFalse((directory / 'gsr-page.json').exists())
            self.assertEqual((directory / 'gsr-page.body').read_bytes(), b'{"features":')

    def test_gsr_page_capture_rejects_other_campaigns(self):
        script = str(ROOT / 'scripts/run-feature-campaign.py')
        options = ['--smoke', '--protocol', 'gsr', '--corpus', 'v2', '--compression', 'identity']
        for overrides in ([], options + ['--limit', '10'], options + ['--v2-diagnostic-subset'],
                          options + ['--protocol', 'ogc'], options + ['--corpus', 'v1']):
            with self.subTest(overrides=overrides):
                result = subprocess.run([sys.executable, '-B', script, '--mode', 'diagnostic',
                                         '--capture-gsr-page', *overrides], capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn('--capture-gsr-page requires', result.stderr)

    def test_exact_count_query_required_only_for_ogc_exact_page(self):
        self.assertTrue(requires_exact_count({}))
        for protocol in ("ogc", "gsr", "wms"):
            for policy in ("Exact", "OmitWhenExpensive"):
                manifest = {"protocol": protocol, "number_matched_policy": policy}
                self.assertEqual(requires_exact_count(manifest), protocol == "ogc" and policy == "Exact")

    def test_validator_uses_full_oracle_including_empty_wrong_order_and_types(self):
        subprocess.run(['node', '--input-type=module', '-e', '''
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source = fs.readFileSync('src/tests/feature-validation.js');
const {validateFeatureResponse: validate} = await import('data:text/javascript;base64,' + source.toString('base64'));
const geometry = {type:'Point',coordinates:[1,2]};
const expected = {features:[{id:1, category:'park', priority:1, geometry}, {id:2, category:'park', priority:2, geometry}], matched:2};
const payload = {type:'FeatureCollection',features:expected.features.map(r => ({type:'Feature',id:r.id,properties:{category:r.category,priority:r.priority},geometry})),numberMatched:2,numberReturned:2};
const check = p => validate(p, expected, 'ogc', ['category','priority']);
assert.equal(check(payload), null);
assert.ok(check({...payload, numberMatched:undefined}));
for (const p of [null, 'malformed JSON', {}, [], {features:[]}, {type:'FeatureCollection',features:[]}, {...payload,features:payload.features.slice(0,1)}]) assert.ok(check(p));
for (const change of [p => p.features.reverse(), p => p.features[1] = p.features[0], p => p.features[0].properties.category='road', p => p.features[0].properties.priority='1', p => p.features[0].geometry.coordinates=[2,1], p => p.numberMatched=1]) {
 const p=structuredClone(payload); change(p); assert.ok(check(p));
}
assert.equal(validate({type:'FeatureCollection',features:[],numberMatched:0}, {features:[],matched:0}, 'ogc', []), null);
assert.ok(validate({features:[]}, {features:[],matched:0}, 'ogc', []));
assert.ok(validate({error:{message:'unsupported'},features:[]}, {features:[],matched:0}, 'gsr', []));
const gsr = {features: expected.features.map(({id,category,priority}) => ({
 attributes:{id,objectid:id,category,priority},geometry:{x:1,y:2}}))};
const checkGsr = p => validate(p, expected, 'gsr', ['category','priority']);
assert.equal(checkGsr(gsr), null);
for (const value of [2, '1', null]) {
 const p=structuredClone(gsr); p.features[0].attributes.objectid=value;
 assert.equal(checkGsr(p), 'unexpected attribute');
}
payload.features[0].properties.objectid=1;
assert.equal(check(payload),'unexpected attribute');
'''], cwd=ROOT, check=True)

    def test_ogc_rejects_conflicting_totals_and_error_envelopes(self):
        subprocess.run(['node', '--input-type=module', '-e', r'''
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source = fs.readFileSync('src/tests/feature-validation.js');
const {validateFeatureResponse} = await import('data:text/javascript;base64,' + source.toString('base64'));
const geometry = {type:'Point', coordinates:[1,2]};
const expected = {features:[{id:1,geometry}], matched:1250};
const page = {type:'FeatureCollection', numberMatched:1250, numberReturned:1,
 features:[{type:'Feature', id:'bench_points.1', properties:{}, geometry}]};
const check = (extra, requireExactCount=true) =>
 validateFeatureResponse({...page,...extra}, expected, 'ogc', [], {requireExactCount});
assert.equal(check({totalFeatures:1250}), null);
assert.equal(check({numberReturned:undefined}), null);
assert.equal(check({numberMatched:undefined}, false), null);
assert.ok(check({numberMatched:undefined, totalFeatures:1250}));
assert.ok(check({numberMatched:undefined, totalFeatures:1}, false));
for (const totalFeatures of [1, 1249, '1250', 'unknown', null]) assert.ok(check({totalFeatures}));
for (const extra of [{numberReturned:1250}, {exceptions:[{text:'failed'}]}, {error:null}]) {
 assert.ok(check(extra));
}
'''], cwd=ROOT, check=True)

    def test_gsr_preflight_separates_an_ignored_order_from_other_mismatches(self):
        subprocess.run(['node', '--input-type=module', '-e', r'''
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const validator = fs.readFileSync('src/tests/feature-validation.js');
const validation = await import('data:text/javascript;base64,' + validator.toString('base64'));
const source = fs.readFileSync('src/tests/feature-campaign.js', 'utf8')
 .replace(/^import .*;$/gm, '').replace('export default function (data)', 'function iterate(data)')
 .replaceAll('export function ', 'function ').replaceAll('export const ', 'const ')
 + fs.readFileSync('src/tests/explicit-errors.js', 'utf8').replaceAll('export function ', 'function ');
const rows = [1,2,3].map(id=>({id,status:'s'+id,geometry:{type:'Point',coordinates:[id,id]}}));
const request = {id:'bbox-small', url:'http://test', expected:{features:rows,matched:3}};
const config = {scenario:request.id, requests:[request], fields:['status'], protocol:'gsr', duration:1,
 phase:'warmup', vus:1, require_exact_count:false};
let features, status = 200, preflight;
class Metric {add() {}}
const context = {...validation,exec:{},__ENV:{CAMPAIGN_INPUT:'input'},open:()=>JSON.stringify(config),
 Counter:Metric,Trend:Metric,console:{log(line){preflight=JSON.parse(line.slice('PREFLIGHT '.length))[0];},error(){}},
 http:{get:()=>({status,headers:{'Content-Type':'application/json'},body:'{"features":[]}',json:()=>({features})})}};
vm.runInNewContext(source, context);
const page = (...ids) => ids.map(id=>({attributes:{id,status:'s'+id},geometry:{x:id,y:id}}));
features = page(1,2,3); context.setup();
assert.equal('returnedIds' in preflight, false);
const fails = () => assert.throws(()=>context.setup(), /Corpus validation failed/);
features = page(3,1,2); fails();
assert.deepEqual([preflight.failure,preflight.returnedIds,preflight.failureIgnoringOrder],
 ['wrong ID sequence',[3,1,2],null]);
features[0].attributes.status = 'other'; fails();
assert.equal(preflight.failureIgnoringOrder, 'wrong attribute: status');
features = page(4,1,2); fails();
assert.equal(preflight.failureIgnoringOrder, 'wrong ID sequence');
for (features of [page(2,2,3), [...page(2,1),{}], [...page(2,1),null]]) { fails(); assert.ok(preflight.failureIgnoringOrder); }
features = page(1,2,3,4); fails();
assert.deepEqual([preflight.failure,preflight.returned,'returnedIds' in preflight], ['wrong feature count',4,false]);
status = 500; fails(); assert.equal(preflight.failure, 'HTTP 500');
'''], cwd=ROOT, check=True)

    def test_gsr_report_lists_paired_page_gaps_without_accepting_the_campaign(self):
        manifest = {'protocol':'gsr','mode':'diagnostic','profile':'test','repetitions':1,'binding':'b',
                    'servers':['honua','geoserver'],'scenarios':['equality'],'corpus':{'limit':100,'dataset':'points'}}
        attempts = [{'id':'pair1-'+s,'server':s,'repetition':1,'status':'failed' if s == 'geoserver' else 'passed',
                     'rows':{},'error':'preflight'} for s in manifest['servers']]
        requests = [{'id':i,'expected':{'features':[],'matched':500}} for i in ('equality','range')]

        def build(honua_failure):
            for attempt in attempts:
                directory = Path(tmp) / attempt['id']
                directory.mkdir(exist_ok=True)
                other = attempt['server'] == 'honua'
                rows = [{'id':'equality','returned':100 if other else 500,'failure':None if other else 'wrong feature count'},
                        {'id':'range','returned':500,'failure':honua_failure if other else 'wrong feature count'}]
                for name, data in (('preflight-preflight.json',rows), ('plugins.json',{'versions':{'gs-gsr':'3.0.3'}}),
                                   ('preflight-input.json',{'requests':requests,'preflight_requests':[]})):
                    (directory / name).write_text(json.dumps(data))
            return report(tmp, manifest, attempts)

        with tempfile.TemporaryDirectory() as tmp:
            result = build('wrong feature count')
            self.assertEqual(result['unsupported_requests'][0]['requests'], ['equality'])
            self.assertFalse(result['valid'])
            text = (Path(tmp) / 'report.md').read_text()
            self.assertIn('unsupported in pair 1: GeoServer 3.0.3 gsr ignores '
                          'resultRecordCount (equality)', text)
            self.assertEqual(build(None)['unsupported_requests'][0]['requests'], ['equality','range'])
            attempts[0]['status'] = 'failed'
            self.assertNotIn('unsupported_requests', build(None))
            attempts[0]['status'] = 'passed'
            (Path(tmp) / 'pair1-honua/preflight-preflight.json').unlink()
            self.assertNotIn('unsupported_requests', report(tmp, manifest, attempts))

    def test_ogc_headers_checked_on_preflight_sampled_and_binary_responses(self):
        subprocess.run(['node', '--input-type=module', '-e', r'''
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const validator = fs.readFileSync('src/tests/feature-validation.js');
const validation = await import('data:text/javascript;base64,' + validator.toString('base64'));
const source = fs.readFileSync('src/tests/feature-campaign.js', 'utf8')
 .replace(/^import .*;$/gm, '').replace('export default function (data)', 'function iterate(data)')
 .replaceAll('export function ', 'function ').replaceAll('export const ', 'const ')
 + fs.readFileSync('src/tests/explicit-errors.js', 'utf8').replaceAll('export function ', 'function ');
const request = {id:'reproject-3857', url:'http://test', output_crs:'EPSG:3857', expected:{features:[],matched:0}};
const config = {scenario:request.id, requests:[request], fields:[], protocol:'ogc', duration:1, phase:'measurement', vus:1};
const payload = {type:'FeatureCollection',features:[],numberMatched:0};
const body = JSON.stringify(payload);
const mercator = 'http://www.opengis.net/def/crs/EPSG/0/3857';
const geographic = '<http://www.opengis.net/def/crs/OGC/1.3/CRS84>';
const json = {'content-type':'Application/Geo+JSON; charset=UTF-8'};
let headers = {...json,'Content-CRS':'<' + mercator + '>'};
let invalid;
let preflight;
class Metric {
 constructor(name) {this.name=name;}
 add(value) {if (this.name==='feature_invalid') invalid=value;}
}
const exec = {scenario:{progress:0.5,iterationInTest:0}};
const context = {...validation,exec,__ENV:{CAMPAIGN_INPUT:'input'},open:()=>JSON.stringify(config),
 Counter:Metric,Trend:Metric,console:{log(line){preflight=JSON.parse(line.slice('PREFLIGHT '.length))[0];},error(){}},
 http:{get:(_,opts)=>({status:200,headers,body:opts.responseType==='text'?body:Uint8Array.from(Buffer.from(body)).buffer,
 json:()=>{assert.equal(opts.responseType,'text');return payload;}})}};
vm.runInNewContext(source, context);
const data = context.setup();
assert.equal(preflight.failureHeaders, undefined);
headers = {...json, 'Content-CRS':'x'.repeat(500), 'Set-Cookie':'private'};
assert.throws(()=>context.setup(), /Corpus validation failed/);
assert.deepEqual(preflight.failureHeaders, {contentType:json['content-type'], contentCrs:'x'.repeat(160)});
headers = {...json,'Content-CRS':'<' + mercator + '>'};
for (const [valid, cases] of [
 [true, [headers, {'Content-Type':'application/json'}, {...json,'content-crs':mercator}]],
 [false, [{}, {'Content-Type':'application/jsonp'}, {'Content-Type':'text/plain; note=application/geo+json'},
          ...[geographic,'','<' + mercator,mercator + ', ' + geographic].map(crs=>({...json,'Content-Crs':crs}))]],
]) {
 for (headers of cases) {
  if (valid) context.setup();
  else assert.throws(()=>context.setup(), /Corpus validation failed/);
  for (const iteration of [0,1]) {
   exec.scenario.iterationInTest=iteration;
   invalid=undefined;
   context.iterate(data);
   assert.equal(invalid, valid ? 0 : 1, JSON.stringify({headers,iteration}));
  }
 }
}
headers = {...json,'Content-Crs':geographic};
const defaultRequest = {...request,output_crs:undefined,bbox_crs:'EPSG:3857'};
assert.equal(context.judge(context.send(defaultRequest), defaultRequest).failure, null);
headers = {...json,'Content-Crs':mercator};
assert.ok(context.judge(context.send(defaultRequest,data.validated[request.id]),defaultRequest,data.validated[request.id]).failure);
'''], cwd=ROOT, check=True)

    def test_k6_completion_boundary_uses_executor_progress_not_wall_clock(self):
        subprocess.run(['node', '--input-type=module', '-e', r'''
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
let source = fs.readFileSync('src/tests/feature-campaign.js', 'utf8')
 .replace(/^import .*;$/gm, '').replace('export default function (data)', 'function iterate(data)')
 .replaceAll('export function ', 'function ').replaceAll('export const ', 'const ');
const records = [];
const config = {scenario:'equality', requests:[{id:'equality',url:'http://test',expected:{features:[],matched:0}}],fields:[], protocol:'ogc', duration:1, phase:'measurement',vus:1};
const exec = {scenario:{progress:0.4,iterationInTest:0}};
let finish=0.5;
class Metric { constructor(name) {this.name=name;} add(value,tags) {records.push({name:this.name,value,tags});} }
const context = {exec, __ENV:{CAMPAIGN_INPUT:'input'}, open:()=>JSON.stringify(config),Counter:Metric,Trend:Metric,
 validateFeatureResponse:()=>null, console, Date:{now:()=>{throw Error('wall clock used');}},
 http:{get:()=>{exec.scenario.progress=finish;return {status:200,headers:{'Content-Type':'application/json'},
 json:()=>({type:'FeatureCollection',features:[]})};}}};
vm.runInNewContext(source+';this.iterate=iterate;', context);
context.iterate();
assert.ok(Math.abs(records.find(r=>r.name==='feature_latency').value-100)<1e-8);
assert.equal(records.find(r=>r.name==='feature_completed').tags.phase,'measurement');
records.length=0;exec.scenario.progress=0.9;finish=1;context.iterate();
assert.equal(records.find(r=>r.name==='feature_completed').tags.phase,'drain');
assert.equal(records.filter(r=>r.name==='feature_latency').length,0);
'''], cwd=ROOT, check=True)

    def test_oracle_orders_limits_counts_and_boundary(self):
        corpus = json.loads((ROOT / 'config/feature-corpus-v1.json').read_text())
        statements = []
        def sql(statement):
            statements.append(statement)
            return [1, 2] if statement.startswith('SELECT json_build_array') else {'features':[], 'matched':0}
        result = oracle(corpus, sql)
        self.assertEqual(len(corpus['requests']), len(result['requests']))
        self.assertIn('ORDER BY id', statements[0])
        self.assertIn('LIMIT 100 OFFSET 0', statements[0])
        self.assertIn('count(*)', statements[0])
        self.assertIn('ST_Intersects', statements[-1])
        self.assertEqual([1, 2, 1.000001, 2.000001], result['requests'][-1]['bbox'])

    def test_urls_do_not_substitute_protocols(self):
        for protocol, marker in [('ogc', '/ogc/'), ('gsr', '/FeatureServer/')]:
            url = request_url('geoserver', protocol, {'filter':"category='park'", 'offset':1000}, 'http://test')
            self.assertIn(marker, url)
            self.assertIn('1000', url)
        with self.assertRaises(ValueError):
            request_url('geoserver', 'wfs', {}, 'http://test')

    def test_gsr_uses_service_layer_ids_independently_of_ogc_collections(self):
        for server in ('honua', 'geoserver'):
            url = request_url(server, 'gsr', {}, 'http://test')
            self.assertIn('/FeatureServer/0/query?', url)
            self.assertIn('resultRecordCount=100', url)
        corpus = json.loads((ROOT / 'config/feature-corpus-v2.json').read_text())
        for table, layer in [('bench_parcels', 1), ('bench_roads', 2), ('bench_admin_boundaries', 3)]:
            url = request_url('honua', 'gsr', {'table': table}, 'http://test', corpus=corpus)
            self.assertIn(f'/FeatureServer/{layer}/query?', url)
        for table, layer in [('bench_admin_boundaries', 0), ('bench_parcels', 1), ('bench_roads', 3)]:
            url = request_url('geoserver', 'gsr', {'table': table}, 'http://test', corpus=corpus)
            self.assertIn(f'/FeatureServer/{layer}/query?', url)
        corpus['tables']['bench_parcels'].update(honua_collection='parcels', honua_gsr_layer='9')
        url = request_url('honua', 'gsr', {}, 'http://test', corpus=corpus)
        self.assertIn('/FeatureServer/9/query?', url)

    def test_measured_samples_exclude_warmup_late_invalid_and_overlapping_tags(self):
        records = []
        def sample(metric, value, phase='measurement', valid='true'):
            records.append({'type':'Point','metric':metric,'data':{'value':value,'tags':{
                'phase':phase,'valid':valid,'request':'equality','query_type':'equality','concurrency':'10'}}})
        for phase, value in [('warmup',900),('measurement',1),('measurement',10),('drain',1000)]:
            sample('feature_started', 1, phase)
            sample('feature_completed', 1, phase)
            sample('feature_latency', value, phase)
            sample('feature_invalid', 0, phase)
        # Marginal HTTP metrics are not counted a second time.
        sample('http_req_duration', 999)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'points.jsonl'
            path.write_text('\n'.join(map(json.dumps, records)))
            result = summarize(path, 2)
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            zipped = path.with_suffix(".jsonl.gz")
            zipped.write_bytes(gzip.compress(raw))
            path.unlink()
            self.assertTrue(artifact_matches(path, digest))
            self.assertEqual(result, summarize(path, 2))
            zipped.write_bytes(gzip.compress(raw + b" "))
            self.assertFalse(artifact_matches(path, digest))
            zipped.write_bytes(gzip.compress(raw)[:-1])
            self.assertFalse(artifact_matches(path, digest))
        self.assertEqual(1, result['throughput'])
        self.assertEqual(10, result['latency_ms']['p95'])
        self.assertEqual(1, result['counts']['drain'])
        self.assertEqual([], result['failures'])

    def test_cancellations_and_missing_points_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'points.jsonl'
            path.write_text(json.dumps({'type':'Point','metric':'feature_started','data':{'value':1,'tags':{}}}))
            result = summarize(path, 30)
            self.assertEqual(1, result['counts']['cancelled'])
            self.assertTrue(result['failures'])

    def test_never_average_overall_percentiles_or_sum_overlapping_tags(self):
        old = load('generate-report')
        self.assertIsNone(old.measured_overall_from_summary({
            'http_reqs{concurrency:10}':{'count':100,'rate':10},
            'http_reqs{concurrency:10,workload:equality}':{'count':100,'rate':10},
            'http_req_duration{concurrency:10}':{'med':2,'p(95)':10,'p(99)':50}}))
        self.assertEqual(100, distribution([1]*94 + [100]*6)['p95'])

    def test_fingerprints_detect_every_drift_dimension(self):
        original = {'workload':'a','image':'b','dataset':'c','configuration':{'pool':6},'harness':'d'}
        for key in original:
            changed = copy.deepcopy(original)
            changed[key] = 'changed'
            self.assertNotEqual(fingerprint(original), fingerprint(changed))
        self.assertEqual(fingerprint(original), fingerprint(dict(reversed(list(original.items())))))

    def test_resume_snapshot_detects_removed_or_changed_harness(self):
        runner = load('run-feature-campaign')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'harness').mkdir()
            file = root / 'harness/workload.js'
            file.write_text('original')
            manifest = {'snapshot_sha256': runner.tree_hashes(root / 'harness')}
            runner.verify_snapshot(root, manifest)
            file.write_text('drift')
            with self.assertRaises(ValueError):
                runner.verify_snapshot(root, manifest)
            file.unlink()
            with self.assertRaises(ValueError):
                runner.verify_snapshot(root, manifest)

    def test_audit_key_is_generated_only_for_fresh_honua_databases(self):
        runner = load('run-feature-campaign')
        variable = 'GEOBENCH_AUDIT_CHAIN_KEY'
        setting = 'AuditLog__ChainVerification__Key'
        services = {name: {'environment': {}} for name in ('honua', 'postgis-honua', 'k6')}
        with patch.dict(runner.os.environ, {variable: 'inherited'}), \
                patch.object(runner, 'command', return_value=json.dumps({'services': services})) as render:
            config = runner.make_compose('owned', 'honua', {})
            self.assertEqual(render.call_args.kwargs['env'][variable], '')
            self.assertEqual(config['services']['honua']['environment'][setting], '${GEOBENCH_AUDIT_CHAIN_KEY:-}')
            self.assertNotIn('inherited', json.dumps(config))

        with patch.object(runner.subprocess, 'run') as start:
            for _ in range(2):
                runner.wait_ready(['compose'], 'honua', None)
            runner.wait_ready(['compose'], 'honua', None, reuse=True)
            runner.wait_ready(['compose'], 'geoserver', None)
        first, second, reused, geo = start.call_args_list
        keys = [call.kwargs['env'][variable] for call in (first, second)]
        self.assertNotEqual(*keys)
        for key, call in zip(keys, (first, second)):
            self.assertEqual(len(base64.b64decode(key, validate=True)), 32)
            self.assertNotIn(key, str(call.args))
            self.assertNotIn('--no-recreate', call.args[0])
        self.assertIn('--no-recreate', reused.args[0])
        self.assertFalse((reused.kwargs.get('env') or {}).get(variable))
        self.assertFalse((geo.kwargs.get('env') or {}).get(variable))

    def test_disposable_kms_is_private_to_honua_and_rejects_other_credentials(self):
        runner = load('run-feature-campaign')
        self.assertIsNone(runner.read_test_kms(None, None))
        env = {"AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
               "AWS_ENDPOINT_URL_KMS": "http://private-kms:4566",
               "Operations__SecretChannel__KeyRingProvider": "AwsKms"}
        for i, key in enumerate(("AwsKmsKeyArn", "AwsKmsConnectionKeyArn")):
            env["Operations__SecretChannel__" + key] = (
                "arn:aws:kms:us-east-1:000000000000:key/aaaaaaaa-bbbb-cccc-dddd-" + str(i) * 12)
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "kms.env"
            file.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
            kms = runner.read_test_kms("private-network", file)
            file.write_text(file.read_text().replace("AWS_SECRET_ACCESS_KEY=test", "AWS_SECRET_ACCESS_KEY=other"))
            with self.assertRaisesRegex(ValueError, "disposable"):
                runner.read_test_kms("private-network", file)
        original = {'services': {name: {'environment': {}} for name in
                    ('honua', 'geoserver', 'postgis-honua', 'postgis-geoserver', 'k6')}}
        with patch.object(runner, 'command', return_value=json.dumps(original)):
            geo = runner.make_compose('owned', 'geoserver', {})
            self.assertEqual(geo, runner.make_compose('owned', 'geoserver', {}, test_kms=kms))
            compose = runner.make_compose('owned', 'honua', {}, test_kms=kms)
            self.assertEqual(compose["networks"]["test-kms"], {"external": True, "name": "private-network"})
            for name, service in compose["services"].items():
                self.assertEqual("test-kms" in service["networks"], name == "honua")
                self.assertEqual("AWS_ENDPOINT_URL_KMS" in service["environment"], name == "honua")

    def test_wms_admission_and_feature_info_settings_are_scoped_to_wms(self):
        runner = load('run-feature-campaign')
        original = {'services': {name: {'environment': {}} for name in
                    ('honua', 'geoserver', 'postgis-honua', 'postgis-geoserver', 'k6')}}
        with patch.object(runner, 'command', return_value=json.dumps(original)):
            def env(server, corpus='v1'):
                cfg = runner.make_compose('owned', server, {}, corpus_key=corpus)
                return cfg['services'][server]['environment']
            self.assertNotIn('EXTRA_JAVA_OPTS', env('geoserver'))
            java = env('geoserver', 'raster')['EXTRA_JAVA_OPTS']
            self.assertTrue(java.startswith(runner.GEOSERVER_EXTRA_JAVA_OPTS))
            self.assertIn('-Dorg.geoserver.wms.featureinfo.render.enabled=false', java)
            self.assertIn('-Dorg.geoserver.wms.featureinfo.minBuffer=3', java)
            self.assertNotIn('Limits__HeavyWork__MaxQueuedOperations', env('honua'))
            honua = env('honua', 'raster')
            self.assertEqual('100', honua['Limits__HeavyWork__MaxQueuedOperations'])
            self.assertEqual('30000', honua['Limits__HeavyWork__AcquireTimeoutMs'])

    def test_planner_profiles_are_isolated_and_have_distinct_configuration_fingerprints(self):
        runner = load('run-feature-campaign')
        original = {'services': {name: {'environment': {'keep': 'value'}} for name in
                    ('honua', 'geoserver', 'postgis-honua', 'postgis-geoserver', 'k6')}}
        with patch.object(runner, 'command', return_value=json.dumps(original)):
            baseline = runner.make_compose('owned', 'honua', {})
            geo = runner.make_compose('owned', 'geoserver', {})
            count = 'Database__DisableJitForSourceSpatialCounts'
            serial = 'Database__PreferSerialBoundedSpatialReads'
            serial_count = 'Database__PreferSerialSourceSpatialCounts'
            baseline_env = baseline['services']['honua']['environment']
            self.assertEqual('false', baseline_env['HONUA_TEST_SCHEMA_HEADERS'])
            self.assertEqual('false', baseline_env[serial])
            self.assertEqual('false', baseline_env[serial_count])
            fingerprints = {fingerprint(baseline)}
            for profile, keys in [('count-jit-off', [count]), ('serial-reads', [serial]),
                                  ('count-jit-off-serial-reads', [count, serial]),
                                  ('serial-counts', [serial_count]),
                                  ('count-jit-off-serial-counts', [count, serial_count]),
                                  ('serial-reads-counts', [serial, serial_count]),
                                  ('count-jit-off-serial-reads-counts', [count, serial, serial_count])]:
                with self.subTest(profile=profile):
                    tuned = runner.make_compose('owned', 'honua', {}, profile)
                    fingerprints.add(fingerprint(tuned))
                    for key in keys:
                        self.assertEqual('true', tuned['services']['honua']['environment'].pop(key))
                        if key in baseline_env:
                            tuned['services']['honua']['environment'][key] = baseline_env[key]
                    self.assertEqual(baseline, tuned)
                    self.assertEqual(geo, runner.make_compose('owned', 'geoserver', {}, profile))
            automatic = runner.make_compose('owned', 'honua', {}, 'automatic-bounded')
            fingerprints.add(fingerprint(automatic))
            for key in (count, serial, serial_count):
                self.assertNotIn(key, automatic['services']['honua']['environment'])
            for key in (serial, serial_count):
                automatic['services']['honua']['environment'][key] = 'false'
            self.assertEqual(baseline, automatic)
            self.assertEqual(geo, runner.make_compose('owned', 'geoserver', {}, 'automatic-bounded'))
            self.assertEqual(9, len(fingerprints))
        with patch.object(runner, 'command') as command:
            with self.assertRaises(ValueError):
                runner.make_compose('owned', 'honua', {}, 'unknown')
            command.assert_not_called()

    def test_coordinator_host_is_explicitly_allowed_without_changing_measured_stack(self):
        runner = load('run-feature-campaign')
        original = {'services': {name: {'environment': {'keep': 'value'}} for name in
                    ('honua', 'geoserver', 'postgis-honua', 'postgis-geoserver', 'k6')}}
        with patch.object(runner, 'command', return_value=json.dumps(original)):
            normal = runner.make_compose('owned', 'honua', {})
            controller = runner.make_compose('owned', 'honua', {}, control_host='host.docker.internal')
            env = controller['services']['honua']['environment']
            self.assertEqual('host.docker.internal', env.pop('HostValidation__AllowedHosts__2'))
            self.assertEqual(normal, controller)
            geo = runner.make_compose('owned', 'geoserver', {})
            self.assertEqual(geo, runner.make_compose('owned', 'geoserver', {}, control_host='host.docker.internal'))
        with patch.object(runner, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'Unknown control host'):
                runner.make_compose('owned', 'honua', {}, control_host='unrecorded.invalid')
            command.assert_not_called()

    def test_cleanup_discovers_stopped_owned_containers(self):
        with patch('feature_runtime.command', return_value='owned') as mocked:
            self.assertEqual(['owned'], owned_ids('mine'))
            self.assertIn('-a', mocked.call_args.args)
            self.assertIn(f'label={LABEL}=mine', mocked.call_args.args)

    def test_images_and_incompatible_plugins(self):
        self.assertTrue(immutable_image('repo@sha256:' + 'a'*64))
        self.assertTrue(immutable_image('sha256:' + 'a'*64))
        self.assertFalse(immutable_image('repo:latest'))
        jars = ['a /lib/gs-main-3.0.1.jar','b /lib/gs-ogcapi-features-3.0.1.jar']
        self.assertTrue(validate_plugin_jars(jars))
        for invalid in [jars[:1], jars+['c /lib/gs-gsr-3.0-SNAPSHOT.jar']]:
            with self.assertRaises(ValueError):
                validate_plugin_jars(invalid, gsr=True)

    def test_cleanup_owned_exact_ids_only(self):
        calls = []
        def docker(*args):
            calls.append(args)
            return json.dumps([{'Config':{'Labels':{LABEL:'mine'}}}]) if 'inspect' in args else ''
        with patch('feature_runtime.command', side_effect=docker):
            cleanup('mine', {'container':['exact-id']})
        self.assertEqual(('docker','container','rm','-f','exact-id'), calls[-1])
        with patch('feature_runtime.command', return_value=json.dumps([{'Config':{'Labels':{LABEL:'someone-else'}}}])) as mocked:
            with self.assertRaises(ValueError):
                cleanup('mine', {'container':['other-id']})
            self.assertEqual(1, mocked.call_count)

    def test_missing_scenarios_interrupted_attempts_and_reruns_remain_invalid(self):
        manifest = {'mode':'comparison','profile':'stable-ogc-source-bounded','repetitions':1,
                    'servers':['honua','geoserver'],'scenarios':['equality'],'binding':'x'}
        attempts = [{'id':'old','server':'honua','repetition':1,'status':'interrupted','rows':{}},
                    {'id':'retry','server':'honua','repetition':1,'status':'passed','rows':{}}]
        with tempfile.TemporaryDirectory() as temp:
            result = report(temp, manifest, attempts)
            self.assertEqual(result, report(temp, manifest, attempts, write=False, replay_workers=2))
            for invalid in (0, 11):
                with self.assertRaises(ValueError):
                    report(temp, manifest, attempts, write=False, replay_workers=invalid)
        self.assertFalse(result['valid'])
        self.assertFalse(result['publishable'])
        self.assertTrue(any('old' in failure for failure in result['failures']))
        self.assertTrue(any('missing scenarios' in failure for failure in result['failures']))

    def test_calibration_requires_both_observer_and_isolated_generator(self):
        self.assertTrue(calibration_failures(None, 'x'))
        evidence = {'binding':'x','local_generator_identity':'local','isolated_generator_identity':'remote'}
        for key in ('observer_off','observer_on','isolated_generator'):
            evidence[key] = [{'throughput':100,'p95':10,'sha256':key+str(i)} for i in range(3)]
        with patch('feature_evidence.calibration_sample_failures', return_value=[]):
            self.assertEqual([], calibration_failures(evidence, 'x'))
            evidence['observer_on'] = [{'throughput':95,'p95':10,'sha256':'observer_on'+str(i)} for i in range(3)]
            self.assertEqual([], calibration_failures(evidence, 'x'))
            evidence['observer_on'] = [{'throughput':94,'p95':10,'sha256':'observer_on'+str(i)} for i in range(3)]
            self.assertTrue(calibration_failures(evidence, 'x'))
        self.assertTrue(calibration_sample_failures({'throughput':100,'p95':10}))
        self.assertTrue(calibration_failures(evidence, 'drifted'))

    def test_calibration_rejects_reused_treatments_and_clock_anomalies(self):
        evidence = {'binding':'x','local_generator_identity':'local','isolated_generator_identity':'remote'}
        for key in ('observer_off','observer_on','isolated_generator'):
            evidence[key] = [{'throughput':100,'p95':10,'sha256':key+str(i)} for i in range(3)]
        evidence['isolated_generator'][0]['sha256'] = evidence['observer_on'][0]['sha256']
        with patch('feature_evidence.calibration_sample_failures', return_value=[]):
            self.assertIn('calibration treatments reuse the same raw artifacts', calibration_failures(evidence, 'x'))
        with tempfile.TemporaryDirectory() as temp:
            raw = Path(temp) / 'raw.jsonl'
            raw.write_text('raw')
            import hashlib
            sample = {'raw_points':str(raw),'sha256':hashlib.sha256(raw.read_bytes()).hexdigest(),
                      'measurement_seconds':120, 'throughput':100,'p95':10}
            with patch('feature_evidence.summarize', return_value={'counts':{'clock_anomalies':1}}):
                self.assertEqual(['clock anomalies in calibration raw samples'], calibration_sample_failures(sample))

    def test_observer_calibration_alternates_and_drains_without_sampling_off_runs(self):
        module = load('run-observer-calibration')
        first = module.observer_order(42, 1)
        self.assertEqual(first[::-1], module.observer_order(42, 2))
        self.assertEqual(first, module.observer_order(42, 3))
        events = []
        class FakeObserver:
            def __init__(self, *args):
                pass
            def __enter__(self):
                events.append('observer-start')
                return self
            def __exit__(self, *args):
                events.append('observer-drained')
            def summary(self):
                return {'samples':2,'failures':[], 'max_database_pressure':{
                    'source_sessions':6, 'source_active':3, 'parallel_workers':0}}
        with tempfile.TemporaryDirectory() as temp:
            raw = Path(temp) / 'raw'
            raw.write_text('raw')
            def run(ids, path, config, name):
                events.append(name)
                return raw, []
            summary = {'failures':[], 'throughput':100, 'latency_ms':{'p95':10}, 'counts':{}, 'requests':{'equality':100}}
            attempt = {'id':'test','repetition':1}
            with patch.object(module, 'Observer', FakeObserver), patch.object(module, 'summarize', return_value=summary):
                result = module.collect_observer_samples(SimpleNamespace(run_k6=run),
                    {'seed':42,'warmup':30,'measurement':30}, ['equality'], Path(temp), {'k6':'k6'}, 'db', {}, attempt, Mock())
        self.assertEqual(['equality-observer_off-warmup', 'equality-observer_off-measurement',
                          'observer-start', 'equality-observer_on-warmup',
                          'equality-observer_on-measurement', 'observer-drained'], events)
        self.assertEqual(2, result['samples'])
        self.assertEqual({'observer_on','observer_off'}, set(attempt['calibration_rows']['equality']))

    def test_container_log_calibration_rechecks_binary_evidence_without_whole_file_reads(self):
        module = load('run-observer-calibration')
        manifest = {'servers': ['honua'], 'binding': 'x', 'host_identity': {'node': 'wsl'},
                    'mode': 'diagnostic', 'warmup': 30, 'measurement': 30}
        payload = b'\xffmixed\r\n'
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            path = directory / 'honua-container.log'
            path.write_bytes(payload)
            attempts = [{'id': 'arm', 'server': 'honua', 'repetition': 1, 'status': 'interrupted',
                         'artifact_sha256': {path.name: hashlib.sha256(payload).hexdigest()}}]
            reason = 'arm: missing or changed artifact honua-container.log'
            with patch.object(Path, 'read_bytes', side_effect=AssertionError('whole log read')):
                before = module.local_report(directory, manifest, attempts, ['equality'])
                self.assertNotIn(reason, before['failures'])
                path.write_bytes(payload + b'changed')
                after = module.local_report(directory, manifest, attempts, ['equality'])
                self.assertIn(reason, after['failures'])

    def test_production_logging_required_for_geoserver_calibration(self):
        module = load('run-observer-calibration')
        manifest = {'servers': ['geoserver'], 'binding': 'x', 'host_identity': {'node': 'wsl'},
                    'mode': 'diagnostic', 'warmup': 30, 'measurement': 30}
        attempt = {'id': 'arm', 'server': 'geoserver', 'repetition': 1, 'status': 'passed'}
        with tempfile.TemporaryDirectory() as temp:
            result = module.local_report(Path(temp), manifest, [attempt], ['equality'])
        self.assertTrue(any('logging' in reason for reason in result['failures']))

    def test_observer_report_retains_interruption_and_cannot_approve_publication(self):
        module = load('run-observer-calibration')
        manifest = {'servers':['honua'],'binding':'x','host_identity':{'node':'wsl'},
                    'mode':'diagnostic','warmup':30,'measurement':30}
        attempts = [{'id':'failed', 'server':'honua', 'repetition':1, 'status':'interrupted'}]
        with tempfile.TemporaryDirectory() as temp:
            result = module.local_report(Path(temp), manifest, attempts, ['equality'])
        self.assertFalse(result['valid'])
        self.assertFalse(result['publishable'])
        self.assertFalse(result['within_five_percent'])
        self.assertTrue(any('interrupted' in reason for reason in result['failures']))

    def test_interrupted_calibration_cleanup_preserves_failed_attempts_and_ownership(self):
        module = load('run-observer-calibration')
        runner = load('run-feature-campaign')
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            ledger = directory / 'observer-test-attempts.json'
            ledger.write_text(json.dumps([{'id':'observer-test-pair1-honua','owner':'mine-observer-test-pair1-honua',
                                          'status':'running'}]))
            with patch.object(runner, 'record_resources', return_value={'container':['stopped-owned-id']}) as discovery, \
                 patch.object(runner, 'cleanup') as cleanup_mock:
                module.recover_interrupted(runner, directory, {'owner':'mine'})
            discovery.assert_called_once_with('mine-observer-test-pair1-honua')
            cleanup_mock.assert_called_once_with('mine-observer-test-pair1-honua', {'container':['stopped-owned-id']})
            attempt = json.loads(ledger.read_text())[0]
            self.assertEqual('interrupted', attempt['status'])
            self.assertTrue(attempt['cleaned'])
            attempt.update({'owner':'someone-else', 'cleaned':False})
            ledger.write_text(json.dumps([attempt]))
            with patch.object(runner, 'cleanup') as cleanup_mock:
                with self.assertRaises(ValueError):
                    module.recover_interrupted(runner, directory, {'owner':'mine'})
            cleanup_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
