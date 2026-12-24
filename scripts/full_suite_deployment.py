"""Tie an archived benchmark to its harness snapshot, images and dataset."""

import re

import benchmark_config
from full_suite_plan import PLAN, SERVERS, load, require, sha256
from geoserver_logging import verified_geoserver_logging
from geoserver_plugins import plugin_inventory


def benchmark_snapshot(directory, runtime):
    """Bind patched runs to the frozen files recorded alongside the calibration and measurements."""
    match = re.fullmatch(r"([a-z0-9-]+)-(?:benchmark|calibration)-[48]cpu-[1-5]", directory.name)
    name = match[1] if match else None
    snapshot = PLAN["benchmark"]["harness_snapshots"].get(name)
    if snapshot is None:
        require(runtime["geobench_dirty"] is False, "unrecorded harness changes")
        return None
    require(runtime["geobench_dirty"] is True and runtime["geobench_commit"] == snapshot["base_commit"],
            f"{name} harness base or patch state differs")
    archive = directory.parent / f"{name}-tools.tar.gz"
    require(archive.is_file() and sha256(archive) == snapshot["tools_sha256"],
            f"{name} missing or changed harness snapshot")
    return snapshot["tools_sha256"]


def benchmark_identity(directory, metadata):
    """Identify the deployment without the workload selection, CPU treatment or arm order."""
    runtimes = [load(directory / f"{server}-runtime.json") for server in SERVERS]
    for server, runtime in zip(SERVERS, runtimes, strict=True):
        require(re.fullmatch("[a-f0-9]{40}", runtime["geobench_commit"])
                and re.fullmatch("[a-f0-9]{64}", runtime["dataset_sha256"]),
                f"{server} lacks a harness revision or dataset digest")
        for service, kind in ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6")):
            actual = runtime["services"][service]
            image = metadata["server_images"][kind]
            require(actual["configured_image"] == image and re.fullmatch("sha256:[a-f0-9]{64}", actual["image_id"])
                    and (not image.startswith("sha256:") or actual["image_id"] == image),
                    f"{service} runtime image differs from declared image")
        if server == "geoserver":
            service = runtime["services"][server]
            gsr = (metadata["server_tuning"].get("geoserver", {}).get("gsr_enabled") is True
                   or bool(benchmark_config.GSR_TRACKS.intersection(metadata["tests"])))
            _, jars = plugin_inventory(service.get("jar_sha256"), "gsr" if gsr else "ogc")
            service["jar_sha256"] = list(jars)
            service["logging"] = verified_geoserver_logging(directory, metadata)
    for field in ("geobench_commit", "dataset_sha256", "geobench_dirty"):
        require(runtimes[0][field] == runtimes[1][field], f"unmatched {field}")
    return {
        "generator": {k: v for k, v in metadata["load_generator"].items() if k != "cpus"},
        "tuning": metadata["server_tuning"],
        "services": [r["services"] for r in runtimes],
        "dataset": runtimes[0]["dataset_sha256"],
        "commit": runtimes[0]["geobench_commit"],
        "tools_sha256": benchmark_snapshot(directory, runtimes[0]),
    }


def check_benchmark_deployments(directories, calibrated):
    for directory in directories:
        metadata = load(directory / "benchmark-metadata.json")
        current = benchmark_identity(directory, metadata)
        for track in metadata["tests"]:
            require(current == calibrated.get(track), f"{track} deployment differs from calibration")
