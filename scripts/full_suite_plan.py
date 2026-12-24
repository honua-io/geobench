"""The planned runs of the full suite, and the checks that every archived run shares."""

import hashlib
import itertools
import runpy
from pathlib import Path

import benchmark_config
import paired_features
import point_query_evidence
import tile_evidence
from evidence_json import unique_json
from feature_contract import (
    ARRIVAL_RATES,
    BUDGET,
    CONCURRENCY,
    CORPORA,
    MODES,
    fingerprint,
    generator_budget,
    protocol_corpus,
)
from feature_runtime import validate_ogc_work_mem

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def load(path):
    return unique_json(path.read_text(encoding="utf-8"), "evidence")


def require(ok, message):
    if not ok:
        raise ValueError(message)


PLAN = load(ROOT / "config/full-suite.json")
REPORT = runpy.run_path(str(HERE / "generate-report.py"))
SERVERS = PLAN["servers"]
REPETITIONS = PLAN["repetitions"]


def feature_scenarios(corpus):
    requests = [r["id"] for r in load(ROOT / CORPORA[corpus])["requests"]]
    return requests + [f"mixed:vus:{n}" for n in CONCURRENCY]


def benchmark_job(track, scenarios):
    spec = PLAN["benchmark"]
    prefix = "MVT" if track == "mvt-tiles" else track.replace("-", "_").upper()
    gsr = track in benchmark_config.GSR_TRACKS
    env = {
        "SERVERS": " ".join(SERVERS), "TESTS": track, "RUNS": "1",
        # Map exports use the default visible layers. Keep v2 layers in their separate feature jobs.
        "GEOBENCH_CORPUS": "v1",
        "GEOBENCH_GENERATOR_HOST": "<generator-host>", "GEOBENCH_SUT_HOST": "<sut-host>",
        "GEOBENCH_GENERATOR_CPUS": str(PLAN["generator_cpus"]),
        "BENCHMARK_MODE": "", "HONUA_NUMBER_MATCHED_POLICY": "Exact",
        "HONUA_GSR_LAYER_ID": "0", "HONUA_STORAGE_PROFILE": "source", "HONUA_WFS_NUMBER_MATCHED_POLICY": "Exact",
        "GEOSERVER_GSR_ENABLED": str(int(gsr)), "AUDIT_SHAPES": "1",
        "STRICT_EQUAL_DB_BUDGET": "1", "STRICT_PAYLOAD_COMPARABLE": "1",
        "CACHE_TIER_DEFAULT": "baseline", "HONUA_REUSE_TABLE_TOTALS": "false",
        "RESULT_TIMESTAMP": "<campaign>",
        f"{prefix}_DURATION": f"{spec['measurement']}s", f"{prefix}_WARMUP": f"{spec['warmup']}s",
    }
    env.update(point_query_evidence.query_env(track))
    if track in tile_evidence.TRACKS:
        env.update(tile_evidence.REQUEST_ENV[track])
        env.update(HONUA_PORT="8081", GEOSERVER_PORT="8082", WMTS_CACHE_POLICY="warm", WMTS_CACHE_TIER="native_tile_delivery")
    if track == "wms-filtered":
        env["WMS_FILTERED_ENCODING"] = "cql"
    if track == "concurrent":
        env.update(CONCURRENT_LEVELS=",".join(scenarios), CONCURRENT_WORKLOADS=",".join(spec["mix"]))
        rows = {s: int(s) for s in scenarios}
    else:
        env[f"{prefix}_SCENARIOS"] = ",".join(scenarios)
        env[f"{prefix}_VUS"] = str(spec["vus"])
        rows = dict.fromkeys(scenarios, spec["vus"])
    orders = [SERVERS if i % 2 == 0 else SERVERS[::-1] for i in range(REPETITIONS)]
    return {"orders": orders, "id": f"benchmark-{track}", "runner": "benchmark", "track": track,
            "scenarios": rows, "env": env, "argv": ["scripts/run-benchmark.sh"]}


def feature_id(protocol, corpus):
    return f"feature-{protocol}" + ("-v2" if corpus == "v2" else "")


def feature_job(protocol, corpus):
    spec = PLAN["feature"]
    scenarios = feature_scenarios(corpus)
    scenarios.remove(spec["first_scenario"])
    scenarios.insert(0, spec["first_scenario"])
    rows = {s: int(s.split(":")[-1]) if s.startswith("mixed:vus:") else 10 for s in scenarios}
    argv = ["python3", "scripts/run-feature-campaign.py", "--mode", "comparison", "--protocol", protocol,
            "--servers", *SERVERS, "--compression", "identity", "--number-matched-policy", "Exact",
            "--honua-profile", spec["honua_profile"], "--seed", str(spec["seed"]), "--aws-kms-instance-profile",
            "--generator-host", "<generator-host>", "--sut-host", "<sut-host>",
            "--generator-cpus", str(PLAN["generator_cpus"]), "--scenarios", ",".join(scenarios),
            "--output", "<output>", "--calibration", "<calibration>", "--resume"]
    if corpus == "v2":
        argv.extend(["--corpus", corpus])
        if protocol == "ogc":
            argv.append("--record-invalid-windows")
    elif corpus == "v1" and protocol == "ogc":
        argv.append("--rotate-v1-controls")
    return {"id": feature_id(protocol, corpus), "runner": "feature", "protocol": protocol, "corpus": corpus,
            "scenarios": rows, "env": {}, "argv": argv}


def raster_job():
    spec = PLAN["raster"]
    rows = {f"{track}/{s}/vu{v}": v for track, names in spec["tracks"].items() for s in names for v in spec["vus"]}
    argv = ["python3", "scripts/run-raster-campaign.py", "--campaign", "<campaign>", "--profile", spec["profile"],
            "--generator-host", "<generator-host>", "--sut-host", "<sut-host>",
            "--generator-cpus", str(PLAN["generator_cpus"]), "--vus", *map(str, spec["vus"]),
            "--repetitions", str(REPETITIONS), "--duration", str(spec["measurement"]),
            "--warmup", str(spec["warmup"]), "--window-mode", spec["window_mode"],
            "--timeout", str(spec["timeout"]), "--keep-going",
            "--wcs", *spec["tracks"]["wcs"], "--export", *spec["tracks"]["cog-export"]]
    return {"id": "raster", "runner": "raster", "scenarios": rows, "env": {}, "argv": argv}


def wms_job(mode):
    spec = PLAN["wms_replay"]
    rows = {f"{p}/vu{v}": v for p in spec["products"] for v in spec["clients"]}
    argv = ["python3", "scripts/replay-wms-raster.py", "--source", "<source>", "--output", "<output>",
            "--project", "<project>", "--honua", "<honua-url>", "--geoserver", "<geoserver-url>",
            "--repeats", str(spec["repetitions"]), "--attempts", str(spec["attempts"]),
            "--clients", *map(str, spec["clients"]), "--warm-per-client", str(spec["warm_per_client"]),
            "--generator-host", "<generator-host>", "--sut-host", "<sut-host>",
            "--generator-cpus", str(PLAN["generator_cpus"]), "--retain-failed-bodies"]
    if mode == "moving":
        argv.append("--moving")
    return {"id": f"wms-{mode}", "runner": "wms_replay", "scenarios": rows,
            "repetitions": spec["repetitions"], "env": {}, "argv": argv}


def inventory():
    tracks = PLAN["benchmark"]["tracks"] | PLAN["raster"]["tracks"]
    separate = PLAN["separate_tracks"]
    require(set(tracks).isdisjoint(separate) and tracks.keys() | separate.keys() == benchmark_config.KNOWN_TRACKS,
            "Unclassified or overlapping benchmark tracks")
    require(SERVERS == ["honua", "geoserver"] and REPETITIONS == MODES["comparison"]["repetitions"],
            "Comparison requires both servers and five repetitions")
    families = PLAN["benchmark"]["calibration_families"]
    require(families.keys() == PLAN["benchmark"]["calibration"].keys()
            and sorted(itertools.chain.from_iterable(families.values())) == sorted(PLAN["benchmark"]["tracks"])
            and all(key in members for key, members in families.items()), "incomplete calibration families")
    definitions = REPORT["TEST_DEFINITIONS"]
    for track, scenarios in tracks.items():
        require(all(benchmark_config.supports_test(s, track, True) for s in SERVERS), f"Unmatched {track}")
        require(sorted(scenarios) == sorted(s["id"] for s in definitions[track]["scenarios"]),
                f"Planned scenarios differ from report definitions for {track}")
    jobs = [benchmark_job(track, scenarios) for track, scenarios in PLAN["benchmark"]["tracks"].items()]
    jobs.extend(feature_job(p, c) for p, c in PLAN["feature"]["protocols"].items())
    jobs.extend(feature_job(p, "v2") for p in PLAN["feature"]["v2_protocols"])
    jobs.append(raster_job())
    jobs.extend(wms_job(mode) for mode in PLAN["wms_replay"]["modes"])
    controls = {j["id"]: sorted(set(j["scenarios"].values()) - {16}) for j in jobs
                if j["runner"] in ("raster", "wms_replay")}
    require(PLAN["supplemental_calibration"] == controls, "incomplete lower-load controls")
    cells = sum(len(j["scenarios"]) for j in jobs)
    return {
        "servers": SERVERS, "repetitions": REPETITIONS, "cells": cells,
        "measurements": sum(len(j["scenarios"]) * j.get("repetitions", REPETITIONS) for j in jobs) * len(SERVERS),
        "jobs": jobs, "benchmark_calibration": PLAN["benchmark"]["calibration"], "calibration_families": families,
        "separate_tracks": {t: {"reason": reason, "scenarios": [s["id"] for s in definitions[t]["scenarios"]]}
                            for t, reason in separate.items()},
        "supplemental_calibration": controls,
        "separate_profiles": PLAN["separate_profiles"],
        "arrival_rate_scenarios": [f"mixed:rate:{n}" for n in ARRIVAL_RATES],
    }


def check_fields(actual, expected):
    for key, value in expected.items():
        item = actual.get(key)
        equal_type = type(item) is type(value) or (type(item) in (int, float) and type(value) in (int, float))
        require(item == value and equal_type,
                f"unexpected or missing {key}: expected {value!r}")


def check_isolation(generator):
    require(generator["generator_host"] and generator["sut_host"]
            and generator["generator_host"] != generator["sut_host"], "missing isolated generator")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def order(rep):
    return SERVERS if rep % 2 else SERVERS[::-1]


def check_v2_ogc_databases(manifest):
    """The full v2 OGC run raises shared memory equally under the original cgroup cap."""
    limits = {"cpus": str(BUDGET["cpus"]), "memory": str(BUDGET["memory_bytes"])}
    for server in SERVERS:
        service = manifest["effective_compose"][server]["services"][f"postgis-{server}"]
        check_fields(service, {"shm_size": 1024 ** 3})
        check_fields(service["deploy"]["resources"]["limits"], limits)


def check_v2_ogc_statistics(directory, attempt):
    prefix = attempt["id"]
    relative = f"{prefix}/post-load.json"
    path = directory / relative
    require(Path(prefix).name == prefix and prefix not in {"", ".."}
            and sha256(path) == attempt["artifact_sha256"][relative], "missing or altered post-load receipt")
    data = load(path)
    tables = sorted(PLAN["feature"]["v2_table_rows"])
    statement = "VACUUM (ANALYZE) " + ", ".join("public." + name for name in tables)
    expected_index = "CREATE INDEX idx_bench_parcels_category_id ON public.bench_parcels USING btree (category, id)"
    require(data["statement"] == statement and data["ready"] is True and data.get("index") == expected_index
            and 0 < data["vacuum_seconds"] <= 610 and 2 <= data["wait_seconds"] <= 300
            and data["workers"][-3:] == [0, 0, 0]
            and all(type(n) is int and n >= 0 for n in data["workers"]),
            "incomplete post-load maintenance")


def feature_plan(directory, jobs):
    """Verify the saved plan and harness before reviewing controls or timing."""
    manifest = load(directory / "campaign.json")
    job = jobs[feature_id(manifest["protocol"], manifest["corpus_key"])]
    spec = PLAN["feature"]
    check_fields(manifest, {
        **MODES["comparison"], "mode": "comparison", "servers": SERVERS,
        "corpus_key": job["corpus"],
        "corpus": protocol_corpus(load(ROOT / CORPORA[job["corpus"]]), manifest["protocol"]),
        "scenarios": list(job["scenarios"]), "honua_profile": spec["honua_profile"],
        "compression": "identity", "number_matched_policy": "Exact", "seed": spec["seed"],
        "honua_compilation": "native-aot", "budget": BUDGET, "generator_budget": generator_budget(PLAN["generator_cpus"]),
        "order": [order(i) for i in range(1, REPETITIONS + 1)],
        "validation_sample_rate": 100, "reuse_fixture": False,
    })
    require(not manifest.get("smoke"), "smoke is not a comparison")
    validate_ogc_work_mem(manifest)
    if "v2_ogc_work_mem_mib" in manifest:
        paired_features.require_design(manifest)
    if job["id"] == "feature-ogc-v2":
        check_v2_ogc_databases(manifest)
    require(manifest["managed_kms"] and manifest["snapshot_sha256"], "missing KMS or harness evidence")
    check_isolation(manifest["isolated_generator"])
    mutable = {"binding", "calibration", "owner", "host", "order", "snapshot_sha256", "fixtures"}
    require(manifest["binding"] == fingerprint({k: v for k, v in manifest.items() if k not in mutable}),
            "feature configuration fingerprint mismatch")
    runpy.run_path(str(HERE / "run-feature-campaign.py"))["verify_snapshot"](directory, manifest)
    return manifest
