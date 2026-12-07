#!/usr/bin/env python3
"""Fingerprint benchmark images and effective container settings without exporting secrets."""
import argparse
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

from experiment import write_json

ASSEMBLIES = ("Honua.Server.dll", "Honua.Core.dll", "Honua.Postgres.dll", "Honua.Protocols.OgcClassic.dll", "Npgsql.dll",
              "Honua.Server.runtimeconfig.json", "Honua.Server.deps.json")


def inspect(name, kind):
    return json.loads(subprocess.check_output(["docker", kind, "inspect", name]))[0]


def resource(container, app):
    info = inspect(container, "container")
    image = inspect(info["Image"], "image")
    host = info["HostConfig"]
    labels = info["Config"]["Labels"]
    data = {"image_id": image["Id"], "image_ref": info["Config"]["Image"], "digests": image["RepoDigests"],
            "cpus": host["NanoCpus"] / 1e9, "memory_bytes": host["Memory"], "entrypoint": info["Config"]["Entrypoint"]}
    env = dict(item.split("=", 1) for item in info["Config"]["Env"])
    if app:
        data["labels"] = {k: v for k, v in labels.items() if k in ("org.opencontainers.image.version",
                          "org.opencontainers.image.revision") or k.startswith("honua.runtime.")}
        data["admission_and_cache"] = {k: v for k, v in env.items() if k.startswith("Limits__Connections__")
                                       or k == "Cache__ResponseCachingEnabled"}
        data["assemblies_sha256"] = {}
        with tempfile.TemporaryDirectory() as tmp:
            for name in ASSEMBLIES:
                subprocess.run(["docker", "cp", f"{container}:/candidate/{name}", tmp], check=True)
                data["assemblies_sha256"][name] = hashlib.sha256((Path(tmp) / name).read_bytes()).hexdigest()
    else:
        data["command"] = info["Config"]["Cmd"]
        data["driver_packages"] = subprocess.check_output(["docker", "exec", container, "apk", "info", "-v",
            "gdal-driver-png", "gdal-driver-jpeg"], text=True).splitlines()
    return data, env


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arm in ("baseline", "candidate", "db"):
        p.add_argument("--" + arm, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    baseline, b_env = resource(args.baseline, True)
    candidate, c_env = resource(args.candidate, True)
    db, _ = resource(args.db, False)
    data = {"baseline": baseline, "candidate": candidate, "database": db, "app_env_differing_keys":
            sorted(k for k in set(b_env) | set(c_env) if b_env.get(k) != c_env.get(k))}
    write_json(args.output, data)
    assert (baseline["cpus"], baseline["memory_bytes"]) == (candidate["cpus"], candidate["memory_bytes"]) == (db["cpus"], db["memory_bytes"])
    assert baseline["admission_and_cache"] == candidate["admission_and_cache"]


if __name__ == "__main__":
    main()
