"""Generator calibration must compare the same products under independent load."""

import copy
import runpy
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from geoserver_logging import expected_logging

compare = runpy.run_path(str(SCRIPTS / "compare-raster-calibration.py"))["compare"]
SERVERS = ("honua", "geoserver")
MEMORY = 4 * 1024**3


def generator(cpus):
    return {
        "cpus": cpus,
        "memory_bytes": MEMORY,
        "mode": "ssh",
        "generator_host": "worker",
        "sut_host": "sut",
    }


def wms(cpus):
    identity = {
        "boot_id": "other",
        "address_space_bytes": MEMORY,
        "affinity": list(range(cpus)),
        "available": list(range(8)),
    }
    config = dict(**generator(cpus), sut_boot_id="sut", identity=identity)
    cell = {
        "product": "small",
        "clients": 16,
        "qualified": True,
        "withheld_reasons": [],
        "arms": {
            s: {"p95_ms": {"median": 25}, "passed_s": {"median": 100}} for s in SERVERS
        },
    }
    return {
        "generator": config,
        "resources_before": {"geoserver": {"logging": expected_logging()}},
        "resources_after": {"geoserver": {"logging": expected_logging()}},
        "resource_errors": [],
        "repetitions": 6,
        "clients": [16],
        "source_sha256": "source",
        "bases": {},
        "moving": False,
        "shared_replay_sha256": "shared",
        "replay_sha256": "driver",
        "attempts_per_block": 512,
        "warm_per_client": 2,
        "cells": [cell],
    }


def raster(cpus):
    config = dict(**generator(cpus), k6_image="image")
    pins = {
        "generator": config,
        "campaign": f"cal-{cpus}",
        "scenarios": {"wcs": ["small", "large"]},
    }
    driver = {
        "cpus": cpus,
        "memory_bytes": MEMORY,
        "mode": "ssh",
        "configured_image": "image",
        "generator_engine_cpus": 8,
        "topology_sha256": "isolated",
    }
    provenance = {arm: {"services": {"driver": dict(driver)}} for arm in SERVERS}
    provenance["geoserver"]["services"]["server"] = {"logging": expected_logging()}
    scenarios = {
        f"wcs/{name}": {
            "eligible_pairs": 5,
            "honua_over_geoserver": {},
            "arms": {
                s: {"p95": {"median": 20}, "rps": {"median": 500}} for s in SERVERS
            },
        }
        for name in ("small", "large")
    }
    pair = {
        "provenance": provenance,
        "issues": [],
        "workload": {},
        "server_tuning": {},
        "scenarios": {key: {"product_sha256": key} for key in scenarios},
    }
    group = {
        "profile": "base",
        "planned_pairs": 5,
        "vus": 16,
        "pairs": [copy.deepcopy(pair) for _ in range(5)],
        "issues": [],
        "scenarios": scenarios,
    }
    return {"manifest": pins, "groups": [group]}


class CalibrationTests(unittest.TestCase):
    def test_matching_logging_overrides_invalidate_calibration(self):
        override = "-Dlog4j2.configurationFile=local"
        for trial in (wms, raster):
            left, right = trial(4), trial(8)
            for summary in (left, right):
                if trial is wms:
                    for phase in ("resources_before", "resources_after"):
                        summary[phase]["geoserver"]["settings"] = {"EXTRA_JAVA_OPTS": override}
                else:
                    for pair in summary["groups"][0]["pairs"]:
                        pair["server_tuning"]["geoserver"] = {"extra_java_opts": override}
            with self.subTest(trial=trial.__name__):
                result = compare(left, right)
                self.assertFalse(result["eligible"])
                self.assertIn("logging", " ".join(result["issues"]))

    def test_identical_invalid_logging_never_qualifies_for_calibration(self):
        for trial in (wms, raster):
            for receipt in (None, {**expected_logging(), "level": "DEFAULT_LOGGING"}):
                left, right = trial(4), trial(8)
                for summary in (left, right):
                    if trial is wms:
                        for phase in ("resources_before", "resources_after"):
                            summary[phase]["geoserver"]["logging"] = receipt
                    else:
                        for pair in summary["groups"][0]["pairs"]:
                            pair["provenance"]["geoserver"]["services"]["server"]["logging"] = receipt
                with self.subTest(trial=trial.__name__, receipt=receipt):
                    result = compare(left, right)
                    self.assertFalse(result["eligible"])
                    self.assertIn("logging", " ".join(result["issues"]))

    def test_each_wms_phase_and_every_tiff_pair_requires_typed_logging(self):
        for phase in ("resources_before", "resources_after"):
            right = wms(8)
            right[phase]["geoserver"]["logging"]["stdOutLogging"] = 1
            self.assertFalse(compare(wms(4), right)["eligible"])
        right = raster(8)
        pair = right["groups"][0]["pairs"][-1]
        pair["provenance"]["geoserver"]["services"]["server"]["logging"]["stdOutLogging"] = 1
        self.assertFalse(compare(raster(4), right)["eligible"])

    def test_equality_or_exactly_five_percent_passes_and_input_is_immutable(self):
        left = wms(4)
        original = copy.deepcopy(left)
        right = wms(8)
        right["cells"][0]["arms"]["honua"]["passed_s"]["median"] = 105
        self.assertTrue(compare(left, right)["eligible"])
        self.assertEqual(left, original)
        self.assertTrue(compare(raster(4), raster(8))["eligible"])

    def test_sensitivity_from_either_server_fails_its_own_row(self):
        right = wms(8)
        right["cells"][0]["arms"]["geoserver"]["p95_ms"]["median"] = 20
        result = compare(wms(4), right)
        self.assertFalse(result["eligible"])
        self.assertEqual(
            [x["server"] for x in result["rows"] if x["eligible"]], ["honua"]
        )

    def test_invalid_or_mismatched_product_isolated_to_its_own_rows(self):
        for reason in ("invalid", "mismatch"):
            right = raster(8)
            group = right["groups"][0]
            if reason == "invalid":
                group["scenarios"]["wcs/small"]["eligible_pairs"] = 4
            else:
                group["pairs"][0]["scenarios"]["wcs/small"]["product_sha256"] = (
                    "different"
                )
            result = compare(raster(4), right)
            self.assertFalse(result["eligible"])
            self.assertEqual(
                [x["scenario"] for x in result["rows"] if x["eligible"]],
                ["wcs/large"] * 2,
            )

    def test_failed_geotiff_pair_carries_only_ineligible_rows_if_real_errors(self):
        first = raster(4)
        pair = first["groups"][0]["pairs"][2]
        pair["issues"] = ["pair report is invalid"]
        for product in pair["scenarios"].values():
            product["arms"] = {server: {"delivery": {"errors": 0}} for server in SERVERS}
        self.assertFalse(compare(first, raster(8))["rows"])
        pair["scenarios"]["wcs/small"]["arms"]["geoserver"]["delivery"]["errors"] = 1
        result = compare(first, raster(8))
        self.assertEqual(len(result["rows"]), 4)
        self.assertFalse(any(row["eligible"] for row in result["rows"]))
        self.assertFalse(result["eligible"])
        pair["issues"].append("no generator")
        self.assertFalse(compare(first, raster(8))["rows"])

    def test_capacity_and_provenance_checks(self):
        right = wms(8)
        right["generator"]["identity"]["boot_id"] = "sut"
        self.assertFalse(compare(wms(4), right)["eligible"])
        self.assertFalse(compare(wms(4), wms(4))["eligible"])
        right = raster(8)
        right["groups"][0]["pairs"][1]["provenance"]["honua"]["services"]["driver"][
            "generator_engine_cpus"
        ] = 6
        self.assertFalse(compare(raster(4), right)["eligible"])
