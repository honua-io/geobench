"""Print the Compose files that give Honua a managed key provider.

Current Honua servers refuse to start in Production without one. A configuration
that selects a provider is kept as it is. Any other gets the disposable KMS emulator.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_KMS_OVERLAY = "config/docker-compose.test-kms.yml"
PROVIDER_SETTING = "Operations__SecretChannel__KeyRingProvider"


def compose_config(*arguments):
    command = ["docker", "compose", "--profile", "honua", "config", *arguments]
    return subprocess.run(command, cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True).stdout


def compose_environment():
    """Compose also reads .env. An exported COMPOSE_FILE replaces the one there."""
    return dict(line.partition("=")[::2] for line in compose_config("--environment").splitlines())


def default_compose_files(separator):
    overrides = [name for name in ("docker-compose.override.yml", "docker-compose.override.yaml") if (ROOT / name).exists()]
    return separator.join(["docker-compose.yml", *overrides[:1]])


def uses_test_kms(compose_files):
    return TEST_KMS_OVERLAY in compose_files


def main():
    environment = compose_environment()
    separator = environment.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
    files = environment.get("COMPOSE_FILE") or default_compose_files(separator)
    honua = json.loads(compose_config("--format", "json"))["services"]["honua"]
    if not honua["environment"].get(PROVIDER_SETTING):
        files = separator.join([files, TEST_KMS_OVERLAY])
    print(files)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"ERROR: Docker Compose could not resolve the Honua service (exit {error.returncode})")
