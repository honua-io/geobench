"""Bind independent raster generator controls to the replayed measurements."""

import copy
import hashlib
import json
import re
from urllib.parse import urlsplit

from evidence_json import unique_json
from geoserver_runtime import release_inventory

SERVERS = ("honua", "geoserver")


def digest(value):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError("missing or invalid raster evidence digest")
    return value


def generator(config):
    """Replay has checked the trial's CPU count and its corresponding affinity."""
    result = copy.deepcopy(config)
    result.pop("cpus")
    if "identity" in result:
        result["identity"].pop("affinity")
    return result


def register_wms_block(rows, seen):
    """Catch repeated measured timings despite relabeling, reordering or recompression."""
    times = sorted((row["start_ns"], row["end_ns"]) for row in rows if row["phase"] == "measure")
    fingerprint = hashlib.sha256(json.dumps(times).encode()).digest()
    if fingerprint in seen:
        raise ValueError("reused WMS request timings")
    seen.add(fingerprint)


def tiff_products(directory, pair, server):
    """Keep both the preflight URL and the remote generator's actual origin."""
    shapes = unique_json((directory / f"{server}-response-shapes.json").read_bytes(), "TIFF shapes")
    endpoints = {}
    for track in pair["workload"]:
        receipt = directory / "generators" / f"{server}-{track}-run1.json"
        endpoints[track] = unique_json(receipt.read_bytes(), "generator receipt")["endpoint"]
    products = {}
    for entry in shapes["entries"]:
        track = entry["suite"]
        name = f"{track}/{entry['request']}"
        url = urlsplit(entry["url"])
        if name in products or url.scheme not in ("http", "https") or not url.netloc:
            raise ValueError(f"invalid or duplicate {server} TIFF request for {name}")
        products[name] = (endpoints[track], entry["url"], digest(entry["sha256"]))
    if products.keys() != pair["scenarios"].keys():
        raise ValueError(f"incomplete {server} TIFF product identity")
    return products


class Measurements:
    """Per-verification state. No input can populate it from a saved report."""

    def __init__(self):
        self.k6_hashes = set()
        self.wms_blocks = set()
        self.wms_pixels = set()
        self._pins = {}

    def _match(self, name, pins, calibration):
        # Compare JSON types exactly and report only the differing field category.
        current = {key: json.dumps(value, sort_keys=True, allow_nan=False) for key, value in pins.items()}
        if name not in self._pins:
            if calibration:
                raise ValueError(f"no measured raster identity for {name}")
            self._pins[name] = current
        for key, value in current.items():
            if self._pins[name][key] != value:
                phase = "calibration" if calibration else "measurement"
                raise ValueError(f"{name} {phase} differs from measured {key}")

    def geotiff(self, summary, directory, *, calibration):
        """Compare every pair, including failed products and lower-load controls."""
        manifest = dict(summary["manifest"])
        manifest.pop("campaign")
        manifest.pop("scenarios")  # Disjoint manifests can group the same products differently.
        manifest["generator"] = generator(manifest["generator"])
        for group in summary["groups"]:
            for pair in group["pairs"]:
                provenance = copy.deepcopy(pair["provenance"])
                products = {}
                for server in SERVERS:
                    if provenance[server]["geobench_dirty"] is not False:
                        raise ValueError("unrecorded GeoTIFF harness changes")
                    provenance[server]["services"]["driver"].pop("cpus")
                    products[server] = tiff_products(directory / pair["results_dir"], pair, server)
                for name, product in pair["scenarios"].items():
                    track, scenario = name.split("/", 1)
                    workload = dict(pair["workload"][track])
                    # Replay checks the selected products and VUs against the manifest.
                    if workload.pop("vus") != group["vus"] or scenario not in workload.pop("selected_scenarios"):
                        raise ValueError(f"inconsistent GeoTIFF workload for {name}")
                    self._match(f"raster/{name}", {
                        "manifest": manifest, "profile": group["profile"], "repetitions": group["planned_pairs"],
                        "provenance": provenance, "server tuning": pair["server_tuning"], "workload": workload,
                        "decoded product": digest(product["product_sha256"]),
                        "requests and TIFF bodies": {arm: products[arm][name] for arm in SERVERS},
                    }, calibration)

    def wms(self, summary, proofs, *, calibration):
        """Compare both fixed PNG oracles and the worker that generates moving windows."""
        config = generator(summary["generator"])
        digest(config["worker_sha256"])
        digest(config["identity"]["python_sha256"])
        resources = copy.deepcopy(summary["resources_before"])
        if resources.keys() != {"honua", "geoserver", "honua-db", "geoserver-db"}:
            raise ValueError("missing or extra WMS runtime")
        for role, runtime in resources.items():
            if not re.fullmatch("sha256:[a-f0-9]{64}", runtime["image_id"]):
                raise ValueError(f"invalid {role} WMS image ID")
            # A fresh container may run the same immutable image and configuration.
            runtime.pop("container_id")
            if role == "geoserver":
                jars = release_inventory(runtime.get("jar_sha256"), runtime.get("image"),
                                         declared="jar_sha256" in runtime)
                if jars is not None:
                    runtime["jar_sha256"] = jars
        bases = summary["bases"]
        if bases.keys() != set(SERVERS) or len(set(bases.values())) != len(SERVERS):
            raise ValueError("missing or duplicated WMS origin")
        for base in bases.values():
            url = urlsplit(base)
            if not url.port or base != f"http://{config['sut_host']}:{url.port}":
                raise ValueError("WMS origin differs from the declared server host")
        oracles = {name: {arm: (proof["arms"][arm]["route"], digest(proof["arms"][arm]["sha256"]))
                          for arm in SERVERS} for name, proof in proofs.items()}
        self._match("wms-moving" if summary["moving"] else "wms-fixed", {
            "source": digest(summary["source_sha256"]), "bases": bases, "generator": config,
            "resources": resources, "oracles": oracles, "repetitions": summary["repetitions"],
            "warmup": summary["warm_per_client"], "replay": digest(summary["replay_sha256"]),
            "shared replay": digest(summary["shared_replay_sha256"]),
        }, calibration)
