#!/usr/bin/env python3
"""Render a Compose override for isolated EC2 benchmarks using managed AWS KMS."""
import argparse
import ipaddress
import json
import os
import re
from pathlib import Path

from feature_managed_kms import kms_binding, kms_compose_environment

ROOT = Path(__file__).resolve().parents[1]


def render(env, raster=False):
    host = ipaddress.IPv4Address(env.get("PRIVATE_SUT_IP", ""))
    if not any(host in ipaddress.ip_network(net) for net in
               ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Set PRIVATE_SUT_IP to the SUT private IPv4 address")
    user = env.get("HONUA_CONTAINER_USER") or "1001:1001"
    if not re.fullmatch(r"[1-9][0-9]*(?::[1-9][0-9]*)?", user):
        raise ValueError("Expected a non-root numeric HONUA_CONTAINER_USER")
    uid, _, gid = user.partition(":")
    storage = "/var/lib/honua/storage"
    settings = {
        **kms_compose_environment(kms_binding(env)),
        "HostValidation__AllowedHosts__2": str(host),
        "FileStorage__LocalStorage__BasePath": storage,
    }
    lines = [
        "services:",
        "  honua:",
        "    pull_policy: never",
        "    tmpfs:",
        f"      - {storage}:uid={uid},gid={gid or uid},mode=0700",
        "    environment:",
        "      Operations__SecretChannel__KeyRingSecret: !reset null",
        "      GEOBENCH_OPERATION_KEYRING_SECRET: !reset null",
        *(f"      {key}: {json.dumps(value)}" for key, value in settings.items()),
        "  geoserver:",
        "    pull_policy: never",
        "    environment:",
        '      INSTALL_EXTENSIONS: "false"',
        '      STABLE_EXTENSIONS: ""',
        '      COMMUNITY_EXTENSIONS: ""',
        "  postgis-honua:",
        "    ports: !override " + ('["127.0.0.1:${RASTER_DB_PORT:-25432}:5432"]' if raster else "[]"),
    ]
    return "\n".join(lines) + "\n"


def prepare_mounts(root):
    # PostgreSQL drops privileges before reading these individual bind mounts.
    # Do not change permissions on HOME or other host files.
    for relative, mode in (("data/small/init.sql", 0o644), ("adapters/honua/init-raster.sh", 0o755),
                           ("adapters/honua/init-logging.sh", 0o755)):
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected regular {relative}. Generate the small fixture first.")
        path.chmod(mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--raster", action="store_true", help="Expose the raster database on loopback")
    args = parser.parse_args()
    content = render(os.environ, args.raster)
    prepare_mounts(ROOT)
    args.output.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    main()
