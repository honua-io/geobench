"""Honua gets a disposable key provider only when the configuration selects none."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import honua_key_provider as key_provider


class KeyProviderTests(unittest.TestCase):
    def selected(self, provider="", environment="", exported=None):
        config = json.dumps({"services": {"honua": {"environment": {key_provider.PROVIDER_SETTING: provider}}}})

        def compose(*arguments):
            return environment if arguments == ("--environment",) else config

        output = io.StringIO()
        with (patch.dict(os.environ, exported or {}, clear=True), contextlib.redirect_stdout(output),
              patch.object(key_provider, "compose_config", side_effect=compose),
              patch.object(key_provider, "default_compose_files", return_value="docker-compose.yml")):
            key_provider.main()
        return output.getvalue().strip()

    def test_a_configuration_without_a_provider_gets_the_emulator(self):
        self.assertEqual(f"docker-compose.yml:{key_provider.TEST_KMS_OVERLAY}", self.selected())
        self.assertTrue(key_provider.uses_test_kms(self.selected()))

    def test_a_selected_provider_is_kept(self):
        files = self.selected("AwsKms", "COMPOSE_FILE=docker-compose.yml:site.yml")
        self.assertEqual("docker-compose.yml:site.yml", files)
        self.assertFalse(key_provider.uses_test_kms(files))

    def test_existing_compose_files_and_their_separator_are_kept(self):
        self.assertEqual(f"a.yml;b.yml;{key_provider.TEST_KMS_OVERLAY}",
                         self.selected(environment="HOME=/x\nCOMPOSE_FILE=a.yml;b.yml",
                                       exported={"COMPOSE_PATH_SEPARATOR": ";"}))

    def test_the_server_uses_the_two_keys_that_the_emulator_creates(self):
        overlay = (ROOT / key_provider.TEST_KMS_OVERLAY).read_text()
        created = set(re.findall(r'_KEY_ID: "?([0-9a-f-]{36})', overlay))
        used = set(re.findall(r':key/([0-9a-f-]{36})', overlay))
        self.assertEqual(2, len(created))
        self.assertEqual(created, used)


class ServerReadinessTests(unittest.TestCase):
    """Run the runner's own readiness functions with a stub for Docker and for the probe."""

    def wait(self, exited):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        functions = "".join(script[script.index(f"\n{name}() {{"):].partition("\n}\n")[0] + "\n}\n" for name in (
            "get_server_service", "server_has_exited", "print_server_failure", "wait_for_server"))
        program = f"""{functions}
server_is_ready() {{ return 1; }}
sleep() {{ echo waited; }}
docker() {{
  case "$*" in
    *"--status exited"*) echo "{exited}" ;;
    *" logs "*) echo "Unhandled exception: no key provider" ;;
  esac
}}
wait_for_server honua
"""
        return subprocess.run(["bash", "-c", program], capture_output=True, text=True, timeout=20, check=False)

    def test_an_exited_server_fails_at_once_and_shows_its_log(self):
        result = self.wait("0123456789ab")
        self.assertEqual(1, result.returncode)
        self.assertNotIn("waited", result.stdout)
        self.assertIn("honua not ready after 0s", result.stdout)
        self.assertIn("Unhandled exception: no key provider", result.stdout)

    def test_a_running_server_that_never_answers_gets_the_full_wait_and_shows_its_log(self):
        result = self.wait("")
        self.assertEqual(1, result.returncode)
        self.assertEqual(60, result.stdout.count("waited"))
        self.assertIn("honua not ready after 300s", result.stdout)
        self.assertIn("Unhandled exception: no key provider", result.stdout)


if __name__ == "__main__":
    unittest.main()
