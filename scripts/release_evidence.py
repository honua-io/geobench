"""Verify one pinned deployment across every arm of an AWS release campaign.

The local k6 container in a paired receipt is a four-CPU fixture. The
remote generator receipts must independently match the release.
"""

import hashlib
import re
from pathlib import Path

from evidence_json import unique_json
from feature_contract import fingerprint
from geoserver_runtime import release_inventory
from point_query_evidence import SMALL, verify_generator

SERVERS = ("honua", "geoserver")
# SHA-256 of seed-42 small SQL, and the v2 fingerprint of small + complex
# SQL produced by run-feature-campaign.py with the default dataset sizes.
COMPLEX = "c34c967687eb95e11440dd70f427dbeeb0eb4a021ad97ee03efb84061a242d26"
ROLES = {*SERVERS, "postgis", "k6"}
PLACEMENT = {"honua": "4-5,12-13", "geoserver": "4-5,12-13", "postgis": "6-7,14-15", "k6": "0-3,8-11"}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _read(path):
    return unique_json(path.read_bytes(), str(path))


def _child(directory, name):
    path = directory / name
    _require(path.resolve().is_relative_to(directory.resolve()) and path.resolve() != directory.resolve(),
             f"expected a child of {directory}: {name}")
    return path


def _pins(release):
    _require(set(release) == {"geoserver_version", "honua_revision", "geobench_commit", "images"}
             and release["geoserver_version"] == "3.0.3", "expected a pinned GeoServer 3.0.3 release")
    for name in ("geobench_commit", "honua_revision"):
        _require(re.fullmatch("[0-9a-f]{40}", release[name]), f"invalid {name}")
    images = release["images"]
    _require(set(images) == ROLES and len(set(images.values())) == len(ROLES)
             and all(re.fullmatch("sha256:[0-9a-f]{64}", image) for image in images.values()),
             "expected four distinct image IDs")


def _harness(receipt, release):
    _require(receipt["geobench_commit"] == release["geobench_commit"]
             and receipt["geobench_dirty"] is False, "GeoBench revision differs or dirty tree")


def _runtime(role, service, release, *, cpus=4, labels=None, jars=None, imagery=False):
    # These are different receipt formats. A configured reference cannot
    # stand in for the container's actual image ID in a replay snapshot.
    feature = labels is not None
    image_key = "image" if feature else "image_id"
    memory_key = "memory" if feature else "memory_bytes"
    _require(service.get(image_key) == release["images"][role],
             f"{role} image differs from release")
    _require(service.get(memory_key) == 4 * 1024**3
             and service["cpuset"] == PLACEMENT[role]
             and (service.get("cpu_nanos") == cpus * 10**9 if imagery else service.get("cpus") == cpus),
             f"{role} CPU or memory budget differs")
    if role == "honua":
        if labels is None:
            labels = service["oci_labels"]
        _require(labels["honua.runtime.compilation"] == "native-aot" and service["coreclr_mapped"] is False,
                 "expected Native AOT without mapped CoreCLR or JIT")
        _require(labels["org.opencontainers.image.revision"] == release["honua_revision"],
                 "Honua source revision differs")
    if role == "geoserver":
        release_inventory(service["jar_sha256"] if jars is None else jars, "", declared=True)


def _services(server):
    return ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6"))


def _paired(directory, release):
    for server in SERVERS:
        receipt = _read(directory / f"{server}-runtime.json")
        _harness(receipt, release)
        _require(receipt["dataset_sha256"] == SMALL, "unexpected small fixture")
        for name, role in _services(server):
            _runtime(role, receipt["services"][name], release)


def _generator(directory, release, tracks):
    _require(tracks, "expected timed generator tracks")
    for track in tracks:
        _require(re.fullmatch("[a-zA-Z0-9_-]+", track), "invalid track name")
        for server, port in (("honua", 8081), ("geoserver", 8082)):
            receipt = _read(directory / "generators" / f"{server}-{track}-run1.json")
            _require(receipt["image_id"] == release["images"]["k6"], "remote k6 image differs from release")
            _require(receipt["server"] == server and receipt["suite"] == track and receipt["run"] == 1
                     and receipt["endpoint"] == f"http://{receipt['sut_host']}:{port}",
                     f"{server}/{track} generator target differs from release")
            verify_generator(track, receipt)


def _benchmark(directory, release):
    _paired(directory, release)
    metadata = _read(directory / "benchmark-metadata.json")
    _require(metadata["load_generator"]["image_id"] == release["images"]["k6"],
             "benchmark k6 image differs from release")
    _generator(directory, release, metadata["tests"])


def _imagery(path, release):
    receipt = _read(path)
    _harness(receipt, release)
    for phase in ("resources_before", "resources_after"):
        for server in SERVERS:
            _runtime(server, receipt[phase][server], release, imagery=True)
            _runtime("postgis", receipt[phase][server + "-db"], release, imagery=True)


def _attempt(directory, attempt, manifest, release, containers):
    server = attempt["server"]
    name = attempt["id"]
    _require(server in SERVERS and Path(name).name == name and name not in ("", "..")
             and attempt["cleaned"] is True, f"invalid or unclean feature attempt {name}")

    def read(filename):
        key = f"{name}/{filename}"
        data = _child(directory, key).read_bytes()
        _require(hashlib.sha256(data).hexdigest() == attempt["artifact_sha256"][key], f"changed {key}")
        return unique_json(data, key)

    receipt = read("runtime.json")
    _require(receipt["docker_engine"] == manifest["host_identity"]["docker_engine"], "changed Docker engine")
    database = read("database.json")
    _require(database["analyzed"] is True and fingerprint(database) == attempt["database_fingerprint"],
             "feature database receipt differs")
    for key, role in _services(server):
        service = receipt[key]
        container = service["container"]
        _require(re.fullmatch("[0-9a-f]{64}", container) and container not in containers,
                 "invalid or reused feature container")
        containers.add(container)
        _require(service["cpuset"] == manifest["effective_compose"][server]["services"][key]["cpuset"],
                 f"changed feature CPU placement for {key}")
        _runtime(role, service, release, cpus=manifest["generator_budget"]["cpus"] if role == "k6" else 4,
                 labels=manifest["images"]["honua"]["labels"],
                 jars=read("plugins.json")["sha256"] if role == "geoserver" else None)


def _feature(directory, release, containers):
    manifest = _read(directory / "campaign.json")
    dataset = {"v1": SMALL, "v2": COMPLEX, "raster": SMALL}[manifest["corpus_key"]]
    _require(manifest["dataset_sha256"] == dataset, "unexpected feature fixture")
    harness = manifest["harness"]
    _require(harness["commit"] == release["geobench_commit"] and harness["dirty"] is False,
             "feature harness differs from release")
    _require({k: v["id"] for k, v in manifest["images"].items()} == release["images"],
             "feature image set differs from release")
    _require(manifest["generator_budget"]["cpus"] in (4, 8)
             and manifest["generator_budget"]["memory_bytes"] == 4 * 1024**3, "invalid generator budget")
    attempts = list(_read(directory / "attempts.json"))
    for pattern in ("observer-*-report.json", "isolated-*-report.json"):
        for report in sorted(directory.glob(pattern)):
            attempts.extend(_read(report)["attempts"])
    _require({a["server"] for a in attempts} == set(SERVERS), "missing paired feature attempts")
    for attempt in attempts:
        _attempt(directory, attempt, manifest, release, containers)


def _raster(path, release, source, *, invalid=False):
    import raster_preflight

    manifest = _read(path)
    scenarios = {f"{suite}/{name}" for suite, names in manifest["scenarios"].items() for name in names}
    _require(manifest["pairs"], "missing GeoTIFF pairs")
    failures = {}
    for pair in manifest["pairs"]:
        directory = _child(path.parent, pair["results_dir"])
        _paired(directory, release)
        _generator(directory, release, manifest["scenarios"])
        failures = raster_preflight.verify(directory, scenarios, source)
        _require(bool(failures) == invalid, f"unexpected GeoTIFF preflight verdict in {directory}")
    return failures


def verify(root, index, source, invalid_raster):
    """Check even excluded rows and both CPU budgets before accepting a release."""
    release = index["release"]
    _pins(release)
    _require("feature_control" not in index, "legacy controls cannot qualify a release")
    containers = set()
    for field in ("feature", "invalid_feature", "fatal_feature"):
        for name in index.get(field, []):
            _feature(_child(root, name), release, containers)
    for name in index["benchmark"]:
        _benchmark(_child(root, name), release)
    for group in index["benchmark_calibration"]:
        for name in group["four"] + group["eight"]:
            _benchmark(_child(root, name), release)
    for name in index.get("unsupported", []):
        path = _child(root, name)
        _paired(path.parent, release)
        for server, response in _read(path)["responses"].items():
            _require(response["image_id"] == release["images"][server], "support probe image differs")
    for name in index["wms_replay"]:
        _imagery(_child(root, name) / "summary.json", release)
    for name in index["raster"]:
        _raster(_child(root, name), release, source)
    for name in index.get("invalid_raster", []):
        path = _child(root, name)
        failures = _raster(path, release, source, invalid=True)
        _require(failures == invalid_raster(path)["failed"], "GeoTIFF pixel failures differ from receipt")
    for field in ("raster_calibration", "wms_calibration", "supplemental_calibration"):
        groups = index.get(field, [])
        for group in groups if isinstance(groups, list) else [groups]:
            for capacity in ("four", "eight"):
                path = _child(root, group[capacity])
                if field == "raster_calibration" or (field == "supplemental_calibration" and group["job"] == "raster"):
                    _raster(path.with_name(_read(path)["manifest"]["campaign"] + "-manifest.json"), release, source)
                else:
                    _imagery(path, release)
    return release
