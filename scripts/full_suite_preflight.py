"""Check the archived preflight of a feature campaign against the server logs and the fixture."""

import re
import runpy
from urllib.parse import urlparse

import gsr_page_gap
import paired_features
from evidence_json import unique_json
from feature_contract import BUDGET, DRAIN_SECONDS, fingerprint, request_url
from full_suite_plan import (
    HERE,
    REPETITIONS,
    SERVERS,
    check_fields,
    load,
    require,
    sha256,
)


def preflight_hashes(directory, attempt, names):
    repetition = attempt["repetition"]
    require(type(repetition) is int and 1 <= repetition <= REPETITIONS and attempt["server"] in SERVERS
            and attempt["id"] == f"pair{repetition}-{attempt['server']}", "invalid preflight attempt")
    for name in names:
        relative = f"{attempt['id']}/{name}"
        path = directory / relative
        require(not path.parent.is_symlink() and not path.is_symlink() and path.is_file()
                and sha256(path) == attempt["artifact_sha256"].get(relative),
                f"missing or modified {relative}")
    return directory / attempt["id"]


def preflight_query(corpus, server, protocol, request, spec, oracle, i):
    table = spec.get("table", corpus.get("table", "bench_points"))
    fields = corpus.get("tables", {}).get(table, {}).get("fields", corpus["fields"])
    query = {k: v for k, v in request.items() if k not in ("url", "expected", "expected_count", "expected_index")}
    if "boundary_id" in spec:
        bbox = query.pop("bbox")
        require(len(bbox) == 4 and bbox[2:] == [v + 0.000001 for v in bbox[:2]], "invalid boundary probe")
    require(query == {**spec, "fields": fields}, f"unexpected {server} preflight request for {spec['id']}")
    url = urlparse(request["url"])
    require(url.scheme == "http" and url.hostname and request["url"] == request_url(
        server, protocol, request, f"{url.scheme}://{url.netloc}", corpus["limit"], corpus),
        f"incorrect {server} preflight URL for {spec['id']}")
    if oracle is not None:
        require(request["expected_index"] == i, "wrong v2 preflight oracle index")
        expected = len(oracle[i]["features"])
        require(request["expected_count"] == expected, "v2 oracle count mismatch")
    else:
        expected = len(request["expected"]["features"])
    return expected


def logged_preflight(path, server, name):
    """Require a single unambiguous k6 receipt matching the archived sidecar."""
    marker = "PREFLIGHT "
    checks = None
    with (path / f"{name}.log").open(encoding="utf-8") as stream:
        for line in stream:
            # The plain-text summary can include "{ expected_response:true }".
            # Parse JSON records even when the marker itself is escaped.
            if not re.match(r'^\s*\{\s*"', line) and marker not in line:
                continue
            entry = unique_json(line, "k6 log")
            message = entry.get("msg") if isinstance(entry, dict) else None
            if isinstance(message, str) and message.startswith(marker):
                require(checks is None, f"{name}: multiple {server} preflight receipts")
                checks = unique_json(message[len(marker):], "PREFLIGHT")
                require(isinstance(checks, list), f"{name}: invalid {server} preflight receipt")
            else:
                require(marker not in line, f"{name}: invalid {server} preflight log")
    require(checks is not None and fingerprint(checks) == fingerprint(load(path / f"{name}-preflight.json")),
            f"{name}: missing or inconsistent {server} preflight receipt")
    return checks


def check_query_logs(directory, manifest, attempts):
    """Check each measured window and pressure probe against its original console output."""
    names = ["pressure-probe"]
    names.extend(f"{scenario}-{phase}" for scenario in manifest["scenarios"]
                 for phase in ("warmup", "measurement"))
    for attempt in attempts:
        for name in names:
            path = preflight_hashes(directory, attempt, [f"{name}.log", f"{name}-preflight.json"])
            logged_preflight(path, attempt["server"], name)


def semantic_receipt(directory, attempt, corpus, protocol):
    corpus_key = f"v{corpus['version']}"
    specifications = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
    expected_ids = [r["id"] for r in specifications]
    server = attempt["server"]
    names = ["preflight.log", "preflight-input.json", "preflight-preflight.json"]
    if corpus_key == "v2":
        names.append("oracle-values.json")
    path = preflight_hashes(directory, attempt, names)
    checks = logged_preflight(path, server, "preflight")
    config = load(path / "preflight-input.json")
    check_fields(config, {"protocol": protocol, "limit": corpus["limit"], "compression": "identity",
                          "require_exact_count": protocol == "ogc"})
    requests = config["requests"] + config["preflight_requests"]
    require([r["id"] for r in checks] == expected_ids == [r["id"] for r in requests],
            f"incomplete or inconsistent {server} preflight receipt")
    failed, passed = [], []
    oracle = None
    if corpus_key == "v2":
        oracle = load(path / "oracle-values.json")
        require(config["expected_file"] == "oracle-values.json" and len(oracle) == len(requests),
                "wrong v2 preflight oracle")
    for i, (request, row, spec) in enumerate(zip(requests, checks, specifications, strict=True)):
        expected = preflight_query(corpus, server, protocol, request, spec, oracle, i)
        require(type(row["expected"]) is int and row["expected"] == expected <= request.get("limit", corpus["limit"]),
                f"missing {server} expectation for {row['id']}")
        if row["failure"]:
            require(isinstance(row["failure"], str), "missing failure reason")
            failure = {k: row.get(k) for k in ("id", "failure", "expected", "returned")}
            if protocol == "gsr" and server == "geoserver":
                answer = oracle[i] if oracle is not None else request["expected"]
                ignored = gsr_page_gap.ignored_parameters(request, row, answer, corpus["limit"])
                if ignored:
                    failure["ignored_parameters"] = list(ignored)
            failed.append(failure)
        else:
            require(row["failure"] is None and type(row["returned"]) is int and row["returned"] == expected,
                    f"invalid {server} preflight success")
            passed.append(row["id"])
    return failed, passed


def check_query_runtime(directory, manifest, attempts):
    """Bind each measured OGC and GSR fixture to its images, resource budgets and database."""
    protocol = manifest["protocol"].upper()
    images = manifest["images"]
    labels = images["honua"]["labels"]
    require(labels["honua.runtime.compilation"] == "native-aot"
            and re.fullmatch("[0-9a-f]{40}", labels["org.opencontainers.image.revision"])
            and re.fullmatch("[0-9a-f]{64}", manifest["dataset_sha256"]), f"invalid {protocol} build or dataset")
    ids = [images[role]["id"] for role in (*SERVERS, "postgis", "k6")]
    require(len(set(ids)) == len(ids) and all(re.fullmatch("sha256:[0-9a-f]{64}", value) for value in ids),
            f"invalid {protocol} images")
    probe = load(directory / "generator-probe.json")
    require(probe["k6_image_id"] == images["k6"]["id"] and probe["docker_cpus"] >= manifest["generator_budget"]["cpus"],
            f"{protocol} generator image or CPU budget differs")
    validate_database = runpy.run_path(str(HERE / "run-feature-campaign.py"))["validate_database"]
    containers, databases = set(), set()
    for attempt in attempts:
        server = attempt["server"]
        path = preflight_hashes(directory, attempt, ["runtime.json", "database.json"])
        runtime = load(path / "runtime.json")
        require(attempt["cleaned"] is True and runtime["docker_engine"] == manifest["host_identity"]["docker_engine"],
                f"invalid {protocol} fixture cleanup or Docker engine")
        services = manifest["effective_compose"][server]["services"]
        for name, role in ((server, server), (f"postgis-{server}", "postgis"), ("k6", "k6")):
            actual = runtime.get(name)
            require(isinstance(actual, dict), f"missing {protocol} runtime: {name}")
            budget = manifest["generator_budget"] if role == "k6" else BUDGET
            check_fields(actual, {"image": images[role]["id"], "cpus": budget["cpus"], "memory": budget["memory_bytes"]})
            container = actual["container"]
            require(re.fullmatch("[0-9a-f]{64}", container) and container not in containers
                    and actual.get("cpuset") == (services[name].get("cpuset") or None),
                    f"invalid or reused {protocol} container or CPU placement: {name}")
            containers.add(container)
        if server == "honua":
            require(runtime[server]["coreclr_mapped"] is False, "expected native Honua runtime")
        database = load(path / "database.json")
        require(database["analyzed"] is True and fingerprint(database) == attempt["database_fingerprint"],
                f"{protocol} database receipt differs from fixture")
        validate_database(database, manifest["corpus_key"])
        databases.add(attempt["database_fingerprint"])
    require(len(databases) == 1, f"{protocol} database fingerprints differ across measurement attempts")


def check_query_streams(directory, manifest, attempts):
    """The raw stream hashes replayed for each window must also be unique across the campaign."""
    protocol = manifest["protocol"].upper()
    seen = set()
    for server in SERVERS:
        receipt = load(directory / f"calibration-{server}.json")
        seen.update(row["sha256"] for group in paired_features.GROUPS for row in receipt[group])
    for pattern in ("observer-*-report.json", "isolated-*-report.json"):
        for report_path in directory.glob(pattern):
            for attempt in load(report_path)["attempts"]:
                seen.update(digest for name, digest in attempt["artifact_sha256"].items()
                            if name.endswith(("-warmup.jsonl", "-measurement.jsonl")))
    for attempt in attempts:
        for scenario in manifest["scenarios"]:
            for phase in ("warmup", "measurement"):
                name = f"{attempt['id']}/{scenario}-{phase}.jsonl"
                digest = attempt["artifact_sha256"].get(name)
                require(digest and digest not in seen, f"missing or reused {protocol} point stream: {name}")
                seen.add(digest)


def _checked_ogc_preflight(directory, manifest, attempt):
    """Independently verify the baseline used to check this fixture's timed k6 inputs."""
    corpus = manifest["corpus"]
    failed, _ = semantic_receipt(directory, attempt, corpus, "ogc")
    require(not failed, f"{attempt['id']}: failed measurement preflight")
    path = preflight_hashes(directory, attempt, ["oracle.json"])
    config = load(path / "preflight-input.json")
    check_ogc_preflight_input(manifest, attempt, config)
    return path, config, load(path / "oracle.json")


def check_ogc_preflight_input(manifest, attempt, config):
    corpus = manifest["corpus"]
    metadata = {k: v for k, v in corpus.items() if k != "requests"}
    check_fields(config, {**metadata, "phase": "warmup", "duration": 1, "drain": DRAIN_SECONDS,
                          "scenario": corpus["requests"][0]["id"], "vus": 1, "validation_sample_rate": 1})
    requests = config["requests"] + config["preflight_requests"]
    host = manifest["isolated_generator"]["sut_host"]
    urls = [urlparse(request["url"]) for request in requests]
    require(urls[0].port and all(url.netloc == f"{host}:{urls[0].port}" for url in urls),
            f"{attempt['id']}: incorrect measurement endpoint")


def query_oracle_fingerprint(source):
    # Ports and product routes differ. Everything else, including the boundary
    # coordinates, exact matched count and all ordered fields, must agree.
    return fingerprint({section: [{k: v for k, v in request.items() if k != "url"}
                                  for request in source[section]]
                        for section in ("requests", "preflight_requests")})


def check_v1_ogc_preflight(directory, manifest, attempt):
    _, config, source = _checked_ogc_preflight(directory, manifest, attempt)
    return check_inline_oracle(manifest, attempt, config, source)


def check_inline_oracle(manifest, attempt, config, source):
    # v1 embeds each expected page in every k6 input, without a separate values file.
    settings = {"protocol", "duration", "drain", "phase", "scenario", "vus",
                "validation_sample_rate", "require_exact_count"}
    inline = {key: value for key, value in config.items() if key not in settings}
    require(set(source) == set(manifest["corpus"]) | {"preflight_requests"}
            and fingerprint(inline) == fingerprint(source),
            f"{attempt['id']}: measurement input differs from the inline database oracle")
    return query_oracle_fingerprint(source)


def check_v2_ogc_preflight(directory, manifest, attempt):
    path, config, source = _checked_ogc_preflight(directory, manifest, attempt)
    requests = config["requests"] + config["preflight_requests"]
    values = load(path / "oracle-values.json")
    queries = source["requests"] + source["preflight_requests"]
    for request, value, query in zip(requests, values, queries, strict=True):
        expected = {k: v for k, v in request.items() if k not in ("expected_index", "expected_count")}
        require("expected" not in request and fingerprint(query) == fingerprint(dict(expected, expected=value)),
                f"{attempt['id']}: measurement input differs from the database oracle")
    return query_oracle_fingerprint(source)
