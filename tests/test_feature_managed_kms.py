import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# The campaign test loader adds scripts to sys.path.
from test_feature_campaign import load

# isort: split
from feature_evidence import report
from feature_managed_kms import (
    CONNECTION,
    KEYRING,
    PREFIX,
    inspected_kms_binding,
    kms_binding,
    kms_compose_environment,
    managed_source_sql,
    require_managed_source,
)

BASE = "arn:aws:kms:us-east-2:123456789012:key/"
SELECTORS = {KEYRING: BASE + "11111111-2222-3333-4444-555555555555",
             CONNECTION: BASE + "11111111-2222-3333-4444-666666666666"}


class ManagedKmsTests(unittest.TestCase):
    def test_binding_is_stable_redacted_and_requires_distinct_production_keys(self):
        binding = kms_binding(SELECTORS)
        self.assertEqual("us-east-2", binding["region"])
        self.assertNotIn(BASE, json.dumps(binding))
        self.assertNotEqual(binding["keyring_arn_sha256"], binding["connection_arn_sha256"])
        relative = "mrk-" + "e" * 32
        for selectors in ({}, {KEYRING: SELECTORS[KEYRING]}, {**SELECTORS, CONNECTION: SELECTORS[KEYRING]},
                          {**SELECTORS, CONNECTION: BASE.replace("aws:", "aws-us-gov:") + relative},
                          {**SELECTORS, CONNECTION: BASE.replace("east-2", "east-1") + relative},
                          {**SELECTORS, CONNECTION: BASE.replace("123456789012", "000000000000") + relative},
                          {**SELECTORS, CONNECTION: BASE.replace("key/", "alias/") + "invalid"},
                          {KEYRING: BASE + relative, CONNECTION: BASE.replace("123456789012", "223456789012") + relative}):
            with self.subTest(selectors=selectors), self.assertRaises(ValueError):
                kms_binding(selectors)

    def test_compose_has_only_honua_selector_references_and_runtime_checks_effective_values(self):
        runner = load("run-feature-campaign")
        binding = kms_binding(SELECTORS)
        original = {"services": {name: {"environment": {"ASPNETCORE_ENVIRONMENT": "Production"}} for name in
                                ("honua", "geoserver", "postgis-honua", "postgis-geoserver", "k6")}}
        original["services"]["honua"]["environment"].update({
            PREFIX + "KeyRingSecret": "env:GEOBENCH_OPERATION_KEYRING_SECRET", "GEOBENCH_OPERATION_KEYRING_SECRET": "legacy"})
        with patch.object(runner, "command", return_value=json.dumps(original)):
            baseline = runner.make_compose("owned", "honua", {})
            config = runner.make_compose("owned", "honua", {}, managed_kms=binding)
            self.assertEqual(runner.make_compose("owned", "geoserver", {}),
                             runner.make_compose("owned", "geoserver", {}, managed_kms=binding))
            with self.assertRaises(ValueError):
                runner.make_compose("owned", "honua", {}, managed_kms=binding, test_kms={"network":"fake"})
        self.assertNotIn(KEYRING, json.dumps(baseline))
        self.assertNotIn(BASE, json.dumps(config))
        self.assertNotIn("legacy", json.dumps(config))
        self.assertEqual({"default"}, set(config["networks"]))
        for name, service in config["services"].items():
            self.assertEqual(name == "honua", KEYRING in json.dumps(service))
        env = config["services"]["honua"]["environment"].copy()
        env.update({PREFIX + "AwsKmsKeyArn": SELECTORS[KEYRING], PREFIX + "AwsKmsConnectionKeyArn": SELECTORS[CONNECTION]})
        entries = [f"{k}={v}" for k, v in env.items()]
        self.assertEqual(binding, inspected_kms_binding(entries, binding))
        for bad in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ROLE_ARN", "AWS_ENDPOINT_URL_KMS",
                    "aws_endpoint_url", "AWS_PROFILE", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
                    "AWS_SHARED_CREDENTIALS_FILE", "DOTNET_ENVIRONMENT", "GEOBENCH_OPERATION_KEYRING_SECRET",
                    PREFIX + "KeyRingSecret", "Operations:SecretChannel:KeyRingProvider", PREFIX.lower() + "keyringprovider"):
            with self.subTest(key=bad), self.assertRaises(ValueError):
                inspected_kms_binding(entries + [bad + "=redacted"], binding)
        for bad in ({PREFIX + "AwsKmsKeyArn": BASE + "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
                    {"AWS_REGION":"us-east-1"}, {"ASPNETCORE_ENVIRONMENT": "Development"},
                    {"AWS_EC2_METADATA_V1_DISABLED": "false"}, {PREFIX + "KeyRingProvider": "VaultTransit"}):
            with self.subTest(keys=list(bad)), self.assertRaises(ValueError):
                inspected_kms_binding([f"{k}={v}" for k, v in {**env, **bad}.items()], binding)

    def test_calibration_checks_selected_keys_before_creating_any_resource(self):
        runner = load("run-feature-campaign")
        changed = {**SELECTORS, CONNECTION: BASE + "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}
        with tempfile.TemporaryDirectory() as temp, patch.object(runner, "verify_snapshot"), patch.dict(os.environ, changed):
            with self.assertRaisesRegex(ValueError, "differ from the prepared campaign"):
                runner.execute_attempt(Path(temp), {"managed_kms": kms_binding(SELECTORS)}, {"server": "honua"}, None)
            self.assertEqual([], list(Path(temp).iterdir()))

    def test_cli_rejects_invalid_combinations_before_resolving_images(self):
        runner = load("run-feature-campaign")
        for args in (["--mode", "comparison", "--test-kms-network", "test"],
                     ["--servers", "geoserver"]):
            with self.subTest(args=args):
                result = subprocess.run(["python3", str(runner.ROOT / "scripts/run-feature-campaign.py"),
                                         "--aws-kms-instance-profile", *args, "--prepare-only"],
                                        env={**os.environ, **SELECTORS}, capture_output=True, text=True, check=False)
                self.assertEqual(2, result.returncode)
                self.assertIn("require Honua with no test emulator", result.stderr)
                self.assertNotIn(BASE, result.stderr)

    def test_report_requires_hashed_source_and_runtime_bound_to_prepared_keys(self):
        binding = kms_binding(SELECTORS)
        runner = load("run-feature-campaign")
        manifest = {"servers": ["honua"], "repetitions": 1, "scenarios": [], "profile": "baseline",
                    "mode": "diagnostic", "binding": "example", "managed_kms": binding}
        attempt = {"id": "trial", "status": "passed", "repetition": 1, "server": "honua", "rows": {}}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            trial = directory / "trial"
            trial.mkdir()
            for source, runtime, omit_hash, valid in [
                (True, binding, False, True), (False, binding, False, False),
                (True, {"provider": "AwsKms"}, False, False), (True, binding, True, False),
            ]:
                runner.write(trial / "managed-source.json", {"managed_source_binding": source})
                runner.write(trial / "runtime.json", {"honua": {"managed_kms": runtime}})
                attempt["artifact_sha256"] = {"trial/" + name: digest for name, digest in runner.tree_hashes(trial).items()}
                if omit_hash:
                    del attempt["artifact_sha256"]["trial/managed-source.json"]
                failures = report(directory, manifest, [attempt])["failures"]
                self.assertEqual(valid, not any("managed KMS evidence" in f for f in failures))
                diagnostic = {k: v for k, v in manifest.items() if k != "managed_kms"}
                diagnostic["test_kms"] = {"network": "test"}
                failures = report(directory, diagnostic, [attempt])["failures"]
                self.assertEqual(source and not omit_hash, not any("managed KMS evidence" in f for f in failures))

    def test_managed_source_proof_and_queries_reject_unexpected_input(self):
        require_managed_source({"managed_source_binding": True})
        for bad in ({}, None, {"managed_source_binding": 1}, {"managed_source_binding": True, "raw": "payload"}):
            with self.assertRaises(ValueError):
                require_managed_source(bad)
        for bad in ([], ["invalid'table"]):
            with self.assertRaises(ValueError):
                managed_source_sql(bad)
        self.assertNotIn(BASE, json.dumps(kms_compose_environment(kms_binding(SELECTORS))))

    def test_each_corpus_table_needs_a_current_published_encrypted_binding(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        # SQLite implements the relational query. Mirror PostgreSQL's JSON boolean return type.
        db.create_function("json_build_object", 2, lambda key, value: json.dumps({key: bool(value)}))
        db.executescript("""
            ATTACH DATABASE ':memory:' AS honua;
            CREATE TABLE honua.metadata_v2_current (environment, revision);
            CREATE TABLE honua.metadata_v2_publications_idx (environment, revision, resource_id, storage_binding_id);
            CREATE TABLE honua.metadata_v2_resources_idx (environment, revision, resource_id, primary_storage_binding_id);
            CREATE TABLE honua.metadata_v2_storage_bindings_idx (environment, revision, resource_id, storage_binding_id, locator, connection_id);
            CREATE TABLE honua.data_connections (connection_id, host, database_name, is_active, secret_ref, encryption_key_version, connection_string_encrypted);
            INSERT INTO honua.metadata_v2_current VALUES ('base', 7);
            INSERT INTO honua.metadata_v2_publications_idx VALUES ('base',7,'points','direct'), ('base',7,'roads',NULL);
            INSERT INTO honua.metadata_v2_resources_idx VALUES ('base',7,'points','unused'), ('base',7,'roads','primary');
            INSERT INTO honua.metadata_v2_storage_bindings_idx VALUES
                ('base',7,'points','direct','public.bench_points','saved'), ('base',7,'roads','primary','bench_roads','saved');
            INSERT INTO honua.data_connections VALUES ('saved','postgis-honua','geobench',TRUE,NULL,2,X'0123');
        """)
        query = managed_source_sql(["bench_points", "bench_roads"])
        require_managed_source(json.loads(db.execute(query).fetchone()[0]))
        for change in (
            "DELETE FROM honua.metadata_v2_publications_idx WHERE resource_id = 'points'",
            "UPDATE honua.metadata_v2_publications_idx SET storage_binding_id = 'unused' WHERE resource_id = 'points'",
            "UPDATE honua.metadata_v2_resources_idx SET primary_storage_binding_id = NULL WHERE resource_id = 'roads'",
            "UPDATE honua.metadata_v2_current SET revision = 6",
            "UPDATE honua.metadata_v2_storage_bindings_idx SET locator = 'other.bench_points' WHERE resource_id = 'points'",
            "UPDATE honua.data_connections SET host = 'other'",
            "UPDATE honua.data_connections SET database_name = 'other'",
            "UPDATE honua.data_connections SET connection_id = 'unused'",
            "UPDATE honua.data_connections SET is_active = FALSE",
            "UPDATE honua.data_connections SET secret_ref = 'legacy'",
            "UPDATE honua.data_connections SET encryption_key_version = 1",
            "UPDATE honua.data_connections SET connection_string_encrypted = X''",
            "UPDATE honua.data_connections SET connection_string_encrypted = NULL",
        ):
            with self.subTest(change=change):
                db.execute(change)
                with self.assertRaises(ValueError):
                    require_managed_source(json.loads(db.execute(query).fetchone()[0]))
                db.rollback()
