import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def runner_module():
    spec = importlib.util.spec_from_file_location('planner_runtime_runner', ROOT / 'scripts/run-feature-campaign.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RuntimePlannerEvidenceTests(unittest.TestCase):
    def receipt(self, runner, environment, profile=None, schema_entries=None, maps='100-200 r-xp 00000000 00:00 0 /app/Honua.Server'):
        if schema_entries is None:
            schema_entries = ["HONUA_TEST_SCHEMA_HEADERS=false"]
        environment = environment + schema_entries + ['AuditLog__ChainVerification__Key=' + 'A' * 43 + '=']
        info = {'Image': 'sha256:pinned', 'HostConfig': {'NanoCpus': 4_000_000_000, 'Memory': 4 * 1024**3},
                'Config': {'Env': environment}}
        images = {'honua': {'id': 'sha256:pinned', 'labels': {'honua.runtime.compilation': 'native-aot'}}}
        with patch.object(runner, 'inspect', return_value=info), \
                patch.object(runner, 'docker_engine_identity', return_value={}), \
                patch('honua_runtime.read_process_file', return_value=maps), \
                patch.object(runner, 'read_process_file', return_value='/app/Honua.Server\x00'):
            if profile is None:
                return runner.runtime_receipt({'honua': 'owned-container'}, images)
            return runner.runtime_receipt({'honua': 'owned-container'}, images, honua_profile=profile)

    def test_runtime_rejects_absent_executable_mapping(self):
        for maps in ("", "malformed", "100-200 rw-p 00000000 00:00 0 [heap]"):
            with self.subTest(maps=maps), self.assertRaisesRegex(ValueError, "executable mappings"):
                self.receipt(runner_module(), [], maps=maps)

    def test_receipt_records_exact_shared_profile_keys_without_database_secrets(self):
        runner = runner_module()
        # Future profiles must not need a second hard-coded receipt allowlist.
        profiles = {**runner.HONUA_PROFILES, 'future-count-profile': {'Database__PreferSerialSourceSpatialCounts': 'true'}}
        keys = set().union(*(set(options) for options in profiles.values()))
        expected = [key + '=true' for key in sorted(keys)]
        excluded = ['Database__Password=secret', 'Database__ConnectionString=secret',
                    'ConnectionStrings__DefaultConnection=secret',
                    'Database__DisableJitForSourceSpatialCountsPassword=secret']
        with patch.object(runner, 'HONUA_PROFILES', profiles):
            result = self.receipt(runner, expected + excluded + ['OgcFeatures__NumberMatchedPolicy=Exact'])
        self.assertEqual(expected + ['OgcFeatures__NumberMatchedPolicy=Exact', 'HONUA_TEST_SCHEMA_HEADERS=false'], result['honua']['environment'])

    def test_runtime_rejects_missing_wrong_and_unrequested_planner_options(self):
        runner = runner_module()
        for profile, options in runner.HONUA_PROFILES.items():
            actual = [key + '=' + value for key, value in options.items()]
            with self.subTest(profile=profile, variant='matching'):
                result = self.receipt(runner, actual, profile)
                self.assertEqual(actual + ['HONUA_TEST_SCHEMA_HEADERS=false'], result['honua']['environment'])
            for key in options:
                for variant in ('missing', 'wrong', 'duplicate'):
                    changed = [entry for entry in actual if not entry.startswith(key + '=')]
                    if variant == 'wrong':
                        changed.append(key + '=' + ('false' if options[key] == 'true' else 'true'))
                    if variant == 'duplicate':
                        changed.extend([key + '=true', key + '=false'])
                    with self.subTest(profile=profile, key=key, variant=variant), self.assertRaisesRegex(ValueError, 'planner.*drift'):
                        self.receipt(runner, changed, profile)
            extras = set().union(*(set(value) for value in runner.HONUA_PROFILES.values())) - options.keys()
            for key in extras:
                with self.subTest(profile=profile, extra=key), self.assertRaisesRegex(ValueError, 'planner.*drift'):
                    self.receipt(runner, actual + [key + '=true'], profile)

    def test_runtime_rejects_test_schema_mode_missing_or_conflicting_evidence(self):
        runner = runner_module()
        options = runner.HONUA_PROFILES['baseline']
        environment = [key + '=' + value for key, value in options.items()]
        for entries in ([], ['HONUA_TEST_SCHEMA_HEADERS=true'],
                        ['HONUA_TEST_SCHEMA_HEADERS=false', 'HONUA_TEST_SCHEMA_HEADERS=true'],
                        ['HONUA_TEST_SCHEMA_HEADERS=false', 'HONUA_TEST_SCHEMA_HEADERS=false']):
            with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, 'test-schema.*drift'):
                self.receipt(runner, environment, 'baseline', entries)

    def test_unknown_profile_fails_before_docker_inspection(self):
        runner = runner_module()
        with patch.object(runner, 'inspect') as inspect, patch.object(runner, 'docker_engine_identity') as engine:
            with self.assertRaisesRegex(ValueError, 'Unknown Honua profile'):
                runner.runtime_receipt({}, {}, honua_profile='unknown')
            inspect.assert_not_called()
            engine.assert_not_called()
