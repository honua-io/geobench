"""Replay one archived WMS attempt against its plan and its generator receipts."""
import base64
import hashlib
from pathlib import Path
from urllib.parse import urlsplit

from feature_contract import (
    ARRIVAL_RATES,
    CONCURRENCY,
    DRAIN_SECONDS,
    fingerprint,
    request_url,
    validation_sample_rate,
)
from feature_error_budget import over_budget, tolerate_explicit_errors
from feature_samples import load_json, summarize
from lookup_oracle import lookup_problem


def require_lookup_features(name, corpus, checks):
    """Take the returned features out of each lookup receipt and check them against the corpus."""
    requests = {request["id"]: request for request in corpus["requests"]}
    for check in checks:
        if check["operation"] == "GetFeatureInfo" and (
                problem := lookup_problem(check.pop("feature_ids", None), requests[check["id"]])):
            raise ValueError(f"{name}: {check['id']} {problem}")


def scheduled_oracle(manifest, attempt, oracle):
    """The requests that the plan sends to this server.

    Docker assigns a fresh port per fixture. The target host, path and query
    must still be those specified by the plan, even if every input was changed.
    """
    corpus = manifest["corpus"]
    port = urlsplit(oracle["requests"][0]["url"]).port
    if not port or not manifest.get("isolated_generator"):
        raise ValueError("Missing isolated WMS target")
    base = f"http://{manifest['isolated_generator']['sut_host']}:{port}"
    return {**corpus, "preflight_requests": [], "requests": [
        {**request, "width": int(request.get("width", corpus.get("width", 256))),
         "height": int(request.get("height", corpus.get("height", 256))),
         "url": request_url(attempt["server"], "wms", request, base, corpus=corpus)}
        for request in corpus["requests"]
    ]}


def require_contract(contract, corpus):
    if (len(contract) != len(corpus["requests"])
            or any(any(check[key] != request[key] for key in ("id", "operation", "crs"))
                   for check, request in zip(contract, corpus["requests"]))):
        raise ValueError("WMS response contract differs from corpus")


def check_generator_run(path, attempt, corpus, name, config):
    """Check the input, status and preflight of one k6 invocation.

    The caller verifies each indexed hash against the retained bytes,
    including uncompressed bytes of archived JSONL streams.
    """
    prefix, hashes = attempt["id"], attempt["artifact_sha256"]
    if any(f"{prefix}/{name}{suffix}" not in hashes for suffix in
           ("-input.json", "-preflight.json", ".log", "-status.json", ".jsonl")):
        raise ValueError(f"{name}: missing WMS artifact hash")
    if fingerprint(load_json(path / f"{name}-input.json")) != fingerprint(config):
        raise ValueError(f"{name}: WMS input differs from schedule")
    status = load_json(path / f"{name}-status.json")
    if (type(status["k6_status"]) is not int or status["k6_status"] != 0
            or status["points_sha256"] != hashes[f"{prefix}/{name}.jsonl"]):
        raise ValueError(f"{name}: failed WMS run or inconsistent generator digest")
    checks = load_json(path / f"{name}-preflight.json")
    for check in checks:
        if check["operation"] == "GetMap":
            # The suite independently verifies each renderer's pixels. Only
            # these two fields can vary between successful map preflights.
            png = base64.b64decode(check.pop("png"), validate=True)
            if not png or hashlib.sha256(png).hexdigest() != check.pop("sha256"):
                raise ValueError(f"{name}: invalid WMS map digest")
    require_lookup_features(name, corpus, checks)
    if checks != [{**row, "failure": None} for row in attempt["response_contract"]]:
        raise ValueError(f"{name}: invalid WMS preflight")


def scenario_load(scenario, corpus):
    """Return the request slots, clients and arrival rate of one planned scenario."""
    fixed = {request["id"] for request in corpus["requests"]}
    mixed = {f"mixed:vus:{v}" for v in CONCURRENCY} | {f"mixed:rate:{r}" for r in ARRIVAL_RATES}
    if scenario not in fixed | mixed:
        raise ValueError(f"{scenario}: unknown WMS scenario")
    slots = corpus["mixed"] if scenario in mixed else [scenario]
    vus = int(scenario.split(":")[2]) if scenario.startswith("mixed:vus:") else 10
    offered = int(scenario.split(":")[2]) if scenario.startswith("mixed:rate:") else None
    return slots, vus, offered


def replay_window(path, manifest, name, phase, slots, sample_rate):
    row = summarize(path / f"{name}.jsonl", manifest[phase], phase, window_requests=set(slots),
                    validation_slots=slots, wms_sample_rate=sample_rate)
    row = tolerate_explicit_errors(row, manifest, phase)
    counts = row["counts"]
    if (row["failures"] or not counts.get("started") or counts.get("dropped")
            or counts.get("clock_anomalies")
            or (not over_budget(row) and not set(slots) <= set(row["requests"]))):
        raise ValueError(f"{name}: incomplete or invalid WMS window")
    return row


def replay_scenario(path, manifest, attempt, scenario, config):
    corpus = manifest["corpus"]
    slots, vus, offered = scenario_load(scenario, corpus)
    windows = {}
    for phase in ("warmup", "measurement"):
        name = f"{scenario}-{phase}"
        check_generator_run(path, attempt, corpus, name, dict(
            config, scenario=scenario.split(":")[0], phase=phase, duration=manifest[phase], vus=vus, rate=offered))
        windows[phase] = replay_window(path, manifest, name, phase, slots, config["validation_sample_rate"])
    return {"warmup": windows["warmup"], **windows["measurement"], "vus": vus, "offered_rate": offered,
            "offered_iterations": offered * manifest["measurement"] if offered else None}


def replay_wms_attempt(directory, manifest, attempt):
    """Check each isolated WMS invocation against the plan and its generator receipt."""
    path = Path(directory) / attempt["id"]
    corpus = manifest["corpus"]
    rate = validation_sample_rate(manifest["validation_sample_rate"])
    oracle = load_json(path / "oracle.json")
    expected = scheduled_oracle(manifest, attempt, oracle)
    if f"{attempt['id']}/oracle.json" not in attempt["artifact_sha256"] or fingerprint(oracle) != fingerprint(expected):
        raise ValueError("WMS oracle differs from the scheduled corpus or endpoint")
    require_contract(attempt["response_contract"], corpus)
    config = {**expected, "protocol": "wms", "duration": 1, "drain": DRAIN_SECONDS,
              "phase": "warmup", "scenario": corpus["requests"][0]["id"], "vus": 1,
              "validation_sample_rate": 1, "compression": manifest["compression"], "require_exact_count": False}
    check_generator_run(path, attempt, corpus, "preflight", config)
    config.update(duration=6, vus=10, validation_sample_rate=rate)
    check_generator_run(path, attempt, corpus, "pressure-probe", {**config, "renderer_passes": 256})
    for scenario in manifest["scenarios"]:
        row = replay_scenario(path, manifest, attempt, scenario, config)
        if fingerprint(attempt["rows"][scenario]) != fingerprint(row):
            raise ValueError(f"{scenario}: mismatched raw WMS scenario")
