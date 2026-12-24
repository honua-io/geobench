"""Check the isolated AWS Compose overlay before it is used by either harness."""
import runpy
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(HERE))
try:
    aws = runpy.run_path(str(HERE / "prepare-aws-compose.py"))
finally:
    sys.path.remove(str(HERE))
BASE = "arn:aws:kms:eu-north-1:111111111111:key/aaaa1111-1111-1111-1111-11111111111"
ENV = {"PRIVATE_SUT_IP": "10.0.0.2", "GEOBENCH_AWS_KMS_KEYRING_ARN": BASE + "1",
       "GEOBENCH_AWS_KMS_CONNECTION_ARN": BASE + "2"}


class AwsComposeTests(unittest.TestCase):
    def test_binding_and_ports(self):
        for raster in (True, False):
            document = aws["render"](ENV, raster=raster)
            self.assertNotIn(BASE, document)
            self.assertIn("GEOBENCH_AWS_KMS_KEYRING_ARN", document)
            self.assertIn("GEOBENCH_AWS_KMS_CONNECTION_ARN", document)
            self.assertIn('HostValidation__AllowedHosts__2: "10.0.0.2"', document)
            self.assertIn("Operations__SecretChannel__KeyRingSecret: !reset null", document)
            self.assertIn("uid=1001,gid=1001,mode=0700", document)
            self.assertIn('INSTALL_EXTENSIONS: "false"', document)
            self.assertEqual("127.0.0.1:" in document, raster)

    def test_invalid_identity_and_sut(self):
        for override in ({"PRIVATE_SUT_IP": "127.0.0.1"}, {"PRIVATE_SUT_IP": "8.8.8.8"},
                         {"HONUA_CONTAINER_USER": "0:0"}, {"HONUA_CONTAINER_USER": "1001:0"},
                         {"GEOBENCH_AWS_KMS_CONNECTION_ARN": BASE + "1"}):
            with self.assertRaises(ValueError):
                aws["render"]({**ENV, **override})

    def test_bind_mount_permissions_are_scoped_to_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = [root / "data/small/init.sql", root / "adapters/honua/init-raster.sh",
                     root / "adapters/honua/init-logging.sh"]
            for file in paths:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch(mode=0o600)
            aws["prepare_mounts"](root)
            self.assertEqual([file.stat().st_mode & 0o777 for file in paths], [0o644, 0o755, 0o755])
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            paths[1].unlink()
            paths[1].symlink_to(paths[0])
            with self.assertRaises(ValueError):
                aws["prepare_mounts"](root)
