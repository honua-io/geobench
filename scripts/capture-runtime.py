#!/usr/bin/env python3
"""Record actual image identities and resource limits without container secrets."""

import argparse
import json
import os
import platform
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from geoserver_logging import require_geoserver_logging_env
from geoserver_runtime import runtime_jars
from honua_runtime import coreclr_mapped, oci_labels, require_audit_chain_key
from point_query_evidence import count_policies, table_total_reuse
from tile_evidence import tile_settings


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def cpu_model(cpuinfo=Path("/proc/cpuinfo")):
    """Hosted runners differ in CPU model. Without it, a slow machine looks like a slow server."""
    if not cpuinfo.exists():
        return None
    return next((line.partition(":")[2].strip() for line in cpuinfo.read_text().splitlines()
                 if line.startswith("model name")), None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    server_service = "qgis-server" if args.server == "qgis" else args.server
    services = {}
    containers = {service: command("docker", "compose", "--profile", args.server, "ps", "-q", service)
                  for service in (server_service, f"postgis-{args.server}", "k6")}
    for service, container_id in containers.items():
        container = json.loads(command("docker", "inspect", container_id))[0]
        image = json.loads(command("docker", "image", "inspect", container["Image"]))[0]
        services[service] = {
            "configured_image": container["Config"]["Image"],
            "image_id": container["Image"],
            "repo_digests": image.get("RepoDigests", []),
            "image_created": image.get("Created"),
            "oci_labels": oci_labels(image, honua=service == "honua"),
            "cpuset": container["HostConfig"].get("CpusetCpus", ""),
            "cpus": container["HostConfig"]["NanoCpus"] / 1e9,
            "memory_bytes": container["HostConfig"]["Memory"],
        }
        if service == "honua":
            env = container["Config"].get("Env") or ()
            require_audit_chain_key(env)
            services[service]["count_policies"] = count_policies(env)
            services[service]["reuse_table_totals"] = table_total_reuse(env)
            settings = tile_settings(env)
            if settings:
                services[service]["tile_settings"] = settings
        if service == "geoserver":
            env = container["Config"]["Env"]
            require_geoserver_logging_env(env)
            # An opt-in raster profile controls native allocations outside the Java heap.
            allocator = {}
            for entry in env:
                name, _, value = entry.partition("=")
                if name in ("MALLOC_ARENA_MAX", "MALLOC_TRIM_THRESHOLD_") and value.isascii() and value.isdecimal():
                    allocator[name] = int(value)
            services[service]["glibc_allocator"] = allocator
            # Extensions are installed at startup and are not covered by the
            # base image digest. Capture every installed JAR's content hash.
            services[service]["jar_sha256"] = runtime_jars(container_id, container["Config"]["Image"])
    if args.server == "honua":
        services["honua"]["coreclr_mapped"] = coreclr_mapped(
            containers["honua"], services["postgis-honua"]["image_id"], services["honua"]["oci_labels"])
    receipt = {
        "captured_at": datetime.now(UTC).isoformat(),
        "geobench_commit": command("git", "rev-parse", "HEAD"),
        "geobench_dirty": bool(command("git", "status", "--porcelain", "--untracked-files=no")),
        "dataset_sha256": command("sha256sum", "data/small/init.sql").split()[0],
        "host": {"platform": platform.platform(), "cpu_model": cpu_model(), "logical_cpus": os.cpu_count(),
                 "load_average": os.getloadavg(), "shared_host": True},
        "load_generator_local": not (os.environ.get("GEOBENCH_GENERATOR_HOST")
                                     or os.environ.get("GEOBENCH_RASTER_GENERATOR_HOST")),
        "services": services,
        # Kept apart from the services, which must match between runs of one deployment.
        "containers": containers,
    }
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    main()
