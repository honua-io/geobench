"""Review archived feature campaigns that failed their preflight, and tracks a server does not support."""

import re
import runpy
from urllib.parse import parse_qs, urlparse

import feature_evidence
import gsr_page_gap
import paired_features
from evidence_json import unique_json
from feature_contract import (
    BUDGET,
    CORPORA,
    DRAIN_SECONDS,
    GSR_CAPTURE_MAX_BYTES,
    fingerprint,
    protocol_corpus,
)
from full_suite_deployment import benchmark_identity
from full_suite_plan import (
    HERE,
    PLAN,
    ROOT,
    SERVERS,
    check_fields,
    feature_id,
    load,
    require,
    sha256,
)
from full_suite_preflight import (
    preflight_hashes,
    preflight_query,
    query_oracle_fingerprint,
    semantic_receipt,
)


def additional_failure(attempt, failed):
    """Explain a failed run with successful semantic checks without exposing raw log text."""
    if failed or attempt["status"] != "failed":
        return []
    messages = {
        "SQL trace requires executed source feature projections":
            "The SQL trace did not verify feature projections",
        "SQL trace requires executed source feature projections and source counts":
            "The SQL trace did not verify both feature projections and source counts",
        "Missing executed Honua planner-profile evidence":
            "The SQL trace did not verify the planner profile",
        "SQL trace requires a plain source count or a stored total":
            "The SQL trace did not show any source count",
        "Stored table total without a known table and database session":
            "The SQL trace stored a table total that it could not bind to a table",
        "Stored table total without an earlier count of its table on its database session":
            "The SQL trace stored a table total that it never counted",
        "Stored table total twice in one database snapshot":
            "The SQL trace stored a table total again without showing a new count",
        "SQL trace has fewer whole-table counts than unfiltered total requests for public.bench_points":
            "The SQL trace showed fewer whole-table counts than requests for a whole-table total",
        "Remembered table total in a Honua run that must not reuse totals":
            "The SQL trace showed table totals reused from the database session in a baseline run",
    }
    detail = messages.get(attempt.get("error"), "A subsequent campaign check failed")
    return [{"server": attempt["server"], "detail": detail}]


def check_geoservices_deployment(benchmarks, ids, source, *, harness=None, geoserver_jars=None):
    """Compare images and any captured extensions with every measured REST deployment."""
    if benchmarks is None:
        return  # Standalone receipt replay without a suite index.
    matched = False
    for directory in benchmarks:
        metadata = load(directory / "benchmark-metadata.json")
        if "geoservices-query" not in metadata["tests"]:
            continue
        deployment = benchmark_identity(directory, metadata)
        for server, services, image in zip(SERVERS, deployment["services"], ids, strict=True):
            require(image == services[server]["image_id"],
                    f"{server} {source} differs from measured GeoServices deployment")
            if server == "geoserver" and geoserver_jars is not None:
                require(tuple(services[server]["jar_sha256"]) == geoserver_jars,
                        "GSR JARs differ from measured GeoServices deployment")
        if harness is not None:
            require(harness["commit"] == deployment["commit"], "different GeoServices harness revision")
        matched = True
    require(matched, f"no measured GeoServices deployment for {source}")


def check_gsr_target(manifest, server, config):
    """Pin every page, including the order probe, to the same deployed service."""
    requests = config["requests"] + config["preflight_requests"]
    urls = [urlparse(r["url"]) for r in requests]
    isolated = manifest.get("isolated_generator")
    target = f"{server}:8080"
    if isolated:
        require(urls and urls[0].port, f"missing {server} GSR service port")
        target = f"{isolated['sut_host']}:{urls[0].port}"
    require(urls and all(url.scheme == "http" and url.netloc == target for url in urls),
            f"incorrect {server} GSR endpoint")


def check_gsr_preflight(directory, manifest, attempt):
    """Bind the timed input to a complete passing preflight for the scheduled corpus."""
    corpus = manifest["corpus"]
    failed, _ = semantic_receipt(directory, attempt, corpus, "gsr")
    require(not failed, f"{attempt['id']}: failed measurement preflight")
    config = load(directory / attempt["id"] / "preflight-input.json")
    metadata = {k: v for k, v in config.items() if k not in ("requests", "preflight_requests")}
    expected = {k: v for k, v in corpus.items() if k != "requests"}
    expected.update(protocol="gsr", phase="warmup", duration=1, drain=DRAIN_SECONDS, vus=1,
                    scenario=corpus["requests"][0]["id"], validation_sample_rate=1, require_exact_count=False)
    if manifest["corpus_key"] == "v2":
        expected["expected_file"] = "oracle-values.json"
    require(fingerprint(metadata) == fingerprint(expected), f"{attempt['id']}: unexpected GSR preflight settings")


def gsr_oracle(path, v2, config):
    """Reconcile both request lists with the database answers before comparing servers."""
    source = load(path / "oracle.json")
    values = load(path / "oracle-values.json") if v2 else None
    index = 0
    problem = "GSR fixture or oracle differs from preflight"
    if v2:
        require(config.get("expected_file") == "oracle-values.json" and isinstance(values, list), problem)
    for section in ("requests", "preflight_requests"):
        require(len(source[section]) == len(config[section]), problem)
        for query, request in zip(source[section], config[section], strict=True):
            answer = query["expected"]
            if v2:
                expected = {k: v for k, v in query.items() if k != "expected"}
                expected.update(expected_index=index, expected_count=len(answer["features"]))
                require(index < len(values) and fingerprint(values[index]) == fingerprint(answer), problem)
            else:
                expected = query
            require(fingerprint(request) == fingerprint(expected), problem)
            index += 1
    if v2:
        require(len(values) == index, problem)
        return sha256(path / "oracle-values.json")
    return query_oracle_fingerprint(source)


def require_gsr_logging(directory, attempt):
    """Failed preflights bypass the usual timed feature report and its logging checks."""
    failures = feature_evidence.geoserver_logging_failures(directory, attempt)
    require(not failures, "; ".join(failures))


def gsr_inputs(directory, manifest, attempts, *, benchmarks=None):
    """Require equal database answers and bind each server to the recorded diagnostic build."""
    check_fields(manifest, {"honua_compilation": "native-aot", "budget": BUDGET})
    images = manifest["images"]
    labels = images["honua"]["labels"]
    revision = labels["org.opencontainers.image.revision"]
    require(labels["honua.runtime.compilation"] == "native-aot" and re.fullmatch("[0-9a-f]{40}", revision)
            and re.fullmatch("[0-9a-f]{64}", manifest["dataset_sha256"]), "invalid GSR build or dataset")
    ids = tuple(images[server]["id"] for server in SERVERS)
    require(len(set(ids)) == 2 and all(re.fullmatch("sha256:[0-9a-f]{64}", value) for value in ids),
            "invalid GSR server images")
    inventories = {paired_features.plugin_identity(directory, attempt, "gsr")[1]
                   for attempt in attempts if attempt["server"] == "geoserver"}
    require(len(inventories) == 1, "missing or inconsistent GSR JAR inventories")
    jars = inventories.pop()
    if benchmarks is not None:
        require(isinstance(manifest.get("harness"), dict), "missing GSR harness")
        check_geoservices_deployment(benchmarks, ids, "GSR campaign", harness=manifest["harness"], geoserver_jars=jars)
    validate_database = runpy.run_path(str(HERE / "run-feature-campaign.py"))["validate_database"]
    fixtures = set()
    for attempt in attempts:
        server = attempt["server"]
        v2 = manifest["corpus_key"] == "v2"
        names = ["runtime.json", "database.json", "oracle.json", "preflight-input.json"]
        if v2:
            names.append("oracle-values.json")
        path = preflight_hashes(directory, attempt, names)
        require_gsr_logging(directory, attempt)
        runtime = load(path / "runtime.json")[server]
        check_fields(runtime, {"image": images[server]["id"], "cpus": BUDGET["cpus"], "memory": BUDGET["memory_bytes"]})
        require(attempt["cleaned"] is True and re.fullmatch("[0-9a-f]{64}", runtime["container"])
                and re.fullmatch("[0-9a-f]{64}", attempt["database_fingerprint"]), "invalid GSR runtime")
        if server == "honua":
            require(runtime["coreclr_mapped"] is False, "expected native Honua runtime")
        database = load(path / "database.json")
        require(isinstance(database, dict) and database.get("analyzed") is True
                and fingerprint(database) == attempt["database_fingerprint"],
                "GSR fixture or oracle differs from database receipt")
        validate_database(database, manifest["corpus_key"])
        if v2:
            counts = PLAN["feature"]["v2_table_rows"]
            check_fields(database, {"table_rows": counts, "rows": sum(counts.values())})
        config = load(path / "preflight-input.json")
        check_gsr_target(manifest, server, config)
        fixtures.add((attempt["database_fingerprint"], gsr_oracle(path, v2, config)))
    require(len(fixtures) == 1, "different GSR fixture or oracle")
    return ids, revision, manifest["dataset_sha256"], fixtures.pop(), jars


def invalid_feature(directory, jobs, *, benchmarks=None):
    """Replay both semantic preflight receipts and separate paired page gaps from other mismatches."""
    manifest = load(directory / "campaign.json")
    require("v2_ogc_work_mem_mib" not in manifest, "tuned OGC requires a measured feature campaign")
    protocol = manifest["protocol"]
    require(protocol == "gsr", "invalid_feature is limited to GSR preflight diagnostics")
    corpus_key = manifest["corpus_key"]
    job = jobs[feature_id(protocol, corpus_key)]
    corpus = protocol_corpus(load(ROOT / CORPORA[job["corpus"]]), protocol)
    check_fields(manifest, {"servers": SERVERS, "corpus_key": job["corpus"], "corpus": corpus,
                            "number_matched_policy": "Exact", "compression": "identity"})
    attempts = [a for a in load(directory / "attempts.json") if a["repetition"] == 1]
    require(sorted(a["server"] for a in attempts) == sorted(SERVERS), "missing paired preflight")
    gsr_inputs(directory, manifest, attempts, benchmarks=benchmarks)
    result = {"job": job["id"], "failures": {}, "passed_requests": {}, "additional_failures": []}
    limits = directory / "diagnostic-limits.json"
    if limits.exists():
        result["limits"] = load(limits)
        maximum = result["limits"]["geoserver_max_features"]
        require(type(maximum) is int and maximum > max(r.get("limit", corpus["limit"]) for r in corpus["requests"]),
                "diagnostic server cap must exceed every requested page")
    for attempt in attempts:
        server = attempt["server"]
        failed, passed = semantic_receipt(directory, attempt, corpus, protocol)
        if failed:
            require(attempt["status"] == "failed", "invalid failure status")
            result["failures"][server] = failed
        result["passed_requests"][server] = passed
        result["additional_failures"].extend(additional_failure(attempt, failed))
    require(result["failures"], "no failed feature preflight")
    # Neither an error nor one server's response can establish a gap on its own.
    gap = {row["id"]: row["ignored_parameters"] for row in result["failures"].get("geoserver", [])
           if "ignored_parameters" in row and row["id"] in result["passed_requests"]["honua"]}
    unverified = any(row["server"] == "honua" for row in result["additional_failures"])
    withheld = unverified or (gap and "honua" in result["failures"])
    if withheld:
        gap = {}  # A server that failed its own checks cannot establish a gap in the other.
    ids = {row["id"] for rows in result["failures"].values() for row in rows} - gap.keys()
    result["mandatory_ordering_failure"] = gsr_page_gap.ORDER_PROBE in ids
    if withheld:
        result["scenarios"] = list(job["scenarios"])
        return result
    explanation = "Both servers passed this request. The campaign stopped before timing"
    result.update(gsr_exclusions(directory, attempts, job, corpus, gap, ids, explanation))
    return result


def gsr_exclusions(directory, attempts, job, corpus, gap, invalid, explanation):
    """Scope each verdict to its own requests. Without a gap, unaffected rows stay unaccounted for.

    The gap maps each request with paired evidence to the parameters it showed were ignored.
    """
    def ignored(scenario):
        requests = corpus["mixed"] if scenario.startswith("mixed:") else [scenario]
        return {name for request in requests for name in gap.get(request, ())}

    groups = gsr_page_gap.split_scenarios(job["scenarios"], corpus["mixed"], gap.keys(), invalid)
    result = {"scenarios": groups["invalid"]}
    if gap:
        geoserver = next(a for a in attempts if a["server"] == "geoserver")
        version = paired_features.plugin_identity(directory, geoserver, "gsr")[0]["gs-gsr"]
        result["unsupported"] = [
            {"scenarios": scenarios, "server": "geoserver", "reason": gsr_page_gap.reason(version, names)}
            for names, scenarios in gsr_page_gap.by_parameters(groups["unsupported"], ignored).items()]
        result["untimed"] = {"scenarios": groups["unaffected"], "reason": explanation}
    return result


def gsr_failed_preflight(directory, manifest, attempt, corpus, *, captured=False):
    check_fields(attempt, {"server": "geoserver", "repetition": 1, "status": "failed", "rows": {},
                           "cleaned": True})
    names = ["runtime.json", "oracle-values.json", "preflight-input.json"]
    if captured:
        check_fields(attempt, {"error": "GSR page retained for offline validation before k6"})
        names.extend(["gsr-page.body", "gsr-page.json"])
    else:
        check_fields(attempt, {"error": "Missing semantic preflight receipt"})
        names.extend(["preflight.log", "geoserver-container.log"])
    path = preflight_hashes(directory, attempt, names)
    require_gsr_logging(directory, attempt)
    require(not (path / "preflight-preflight.json").exists(), "use semantic preflight evidence when available")
    runtime = load(path / "runtime.json")["geoserver"]
    check_fields(runtime, {"image": manifest["images"]["geoserver"]["id"], "cpus": 4, "memory": 4 * 1024**3})
    require(re.fullmatch(r"[0-9a-f]{64}", runtime["container"]), "missing fresh GeoServer identity")
    config = load(path / "preflight-input.json")
    check_gsr_target(manifest, "geoserver", config)
    check_fields(config, {"protocol": "gsr", "tables": manifest["corpus"]["tables"], "limit": 100,
                          "compression": "identity", "vus": 1, "expected_file": "oracle-values.json",
                          "require_exact_count": False})
    requests = config["requests"] + config["preflight_requests"]
    specs = corpus["requests"] + [{"id": "ordering-desc", "order": "desc"}]
    require([r["id"] for r in requests] == [r["id"] for r in specs], "must attempt the entire GSR preflight")
    oracle = load(path / "oracle-values.json")
    require(len(oracle) == len(specs) and oracle[0]["matched"] > 100 and len(oracle[0]["features"]) == 100,
            "missing v2 parcel oracle")
    for i, (request, spec) in enumerate(zip(requests, specs, strict=True)):
        preflight_query(manifest["corpus"], "geoserver", "gsr", request, spec, oracle, i)
    first = requests[0]
    return path, runtime, first, oracle[0]["matched"]


def gsr_page_failure(directory, manifest, attempt, corpus):
    """Count the uncapped response offline, independently of the generator's memory limit."""
    path, runtime, first, matched = gsr_failed_preflight(directory, manifest, attempt, corpus, captured=True)
    body = path / "gsr-page.body"
    receipt = load(path / "gsr-page.json")
    check_fields(receipt, {"url": first["url"], "status": 200, "encoding": "identity", "bytes": body.stat().st_size})
    require(receipt["bytes"] <= GSR_CAPTURE_MAX_BYTES, "invalid GSR capture size")
    features = load(body).get("features")
    require(isinstance(features, list) and 100 < len(features) <= matched
            and all(isinstance(f, dict) and isinstance(f.get("attributes"), dict)
                    and isinstance(f.get("geometry"), dict) for f in features),
            "expected a complete oversized GSR feature page")
    return {"container": runtime["container"], "time": receipt["time"], "matched": matched,
            "expected": 100, "returned": len(features), "request": first["id"],
            "failure": "resultRecordCount exceeded"}


def gsr_heap_failure(directory, manifest, attempt, corpus):
    """A failed setup, timeout by itself, or unrelated JVM error is inconclusive."""
    path, runtime, first, matched = gsr_failed_preflight(directory, manifest, attempt, corpus)
    logs = [unique_json(line, "preflight") for line in (path / "preflight.log").read_text().splitlines() if line.strip()]
    require(not any(entry.get("msg", "").startswith("PREFLIGHT ") for entry in logs),
            "unexpected semantic preflight receipt in GSR heap failure")
    timeout = [entry for entry in logs if entry.get("msg") == "Request Failed"
               and entry.get("error") == f'Get "{first["url"]}": request timeout']
    require(len(timeout) == 1, "missing parcel timeout from k6")
    trace = (path / "geoserver-container.log").read_text()
    require(re.search(r"java\.lang\.OutOfMemoryError: Java heap space\n(?:\s*at [^\n]+\n){0,20}"
                      r"\s*at org\.geoserver\.gsr\.(?:api\.map\.QueryController\.query|translate\.feature\.FeatureEncoder\.feature)\(",
                      trace), "missing GeoServer GSR heap failure")
    return {"container": runtime["container"], "time": timeout[0]["time"], "matched": matched,
            "expected": 100, "request": first["id"], "failure": "java.lang.OutOfMemoryError: Java heap space"}


def fatal_feature(directories, jobs, *, benchmarks=None):
    """Retain the scope of a mandatory preflight failure without attributing every request to the crash."""
    require(len(directories) == 2, "need two independent GSR parcel failures")
    job = jobs["feature-gsr-v2"]
    corpus = protocol_corpus(load(ROOT / CORPORA["v2"]), "gsr")
    runs = []
    additional = []
    owners = set()
    inputs = set()
    for i, directory in enumerate(directories):
        manifest = load(directory / "campaign.json")
        check_fields(manifest, {"servers": SERVERS, "corpus_key": "v2", "protocol": "gsr", "mode": "diagnostic",
                                "smoke": True, "compression": "identity", "number_matched_policy": "Exact",
                                "reuse_fixture": False, "repetitions": 1, "honua_compilation": "native-aot",
                                "budget": BUDGET})
        require(manifest["corpus"] == corpus and not (directory / "diagnostic-limits.json").exists(),
                "unmatched or capped GSR diagnostic")
        attempts = load(directory / "attempts.json")
        require([a["server"] for a in attempts] == SERVERS, "expected exactly one paired GSR attempt")
        honua, geoserver = attempts
        if manifest.get("capture_gsr_page") is True:
            runs.append(gsr_page_failure(directory, manifest, geoserver, corpus))
        else:
            runs.append(gsr_heap_failure(directory, manifest, geoserver, corpus))
        owners.add(manifest["owner"])
        inputs.add(gsr_inputs(directory, manifest, attempts, benchmarks=benchmarks))
        failed, passed = semantic_receipt(directory, honua, corpus, "gsr")
        check_fields(honua, {"repetition": 1})
        require(honua["status"] in {"failed", "passed"} and (not failed or honua["status"] == "failed"),
                "inconsistent Honua preflight result")
        additional.extend(additional_failure(honua, failed))
        if i == 0:
            first_checks = (failed, passed)
        else:
            require(first_checks == (failed, passed), "inconsistent Honua preflight checks")
    require(len(owners) == 2 and len({r["container"] for r in runs}) == 2 and len({r["time"] for r in runs}) == 2
            and len(inputs) == 1, "GSR failures must use distinct containers and the same fixture and image")
    result = {"job": job["id"], "server": "geoserver", "failures": runs, "scenarios": list(job["scenarios"]),
              "honua_failures": failed, "honua_passed_requests": passed, "additional_failures": additional}
    gap = {} if failed or additional else gsr_captured_gap(runs, passed)
    if gap:
        explanation = (f"GeoServer never received this request. Its preflight stopped at {runs[0]['request']}, "
                       "so a gap here would only be inferred from that request")
        result.update(gsr_exclusions(directory, attempts, job, corpus, gap, set(), explanation))
    return result


def gsr_captured_gap(runs, passed):
    """Pair two captured pages with the other server's passing check of the same request.

    The captures say nothing about requests that GeoServer never received.
    """
    probe = runs[0]["request"]
    if probe in passed and all(run["request"] == probe and run.get("returned") == run["matched"] for run in runs):
        return {probe: ("resultRecordCount",)}
    return {}


def rejects_pbf_format(data):
    """Only an unqualified format rejection can cover pages beyond the probe."""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict) or type(error.get("code")) is not int or error["code"] not in (400, 406, 415, 501):
        return False
    details = error.get("details", [])
    if not isinstance(details, list) or data.keys() != {"error"} or error.keys() - {"code", "message", "details"}:
        return False
    rejection = r"(?:(?:output )?format ['\"]?pbf['\"]?|pbf(?: (?:output )?format)?) (?:is )?(?:not supported|unsupported)\.?"
    explicit = False
    for text in [error.get("message", ""), *details]:
        if not isinstance(text, str):
            return False
        if re.fullmatch(rejection, text.strip(), re.IGNORECASE):
            explicit = True
        elif text.strip().casefold() not in ("", "output format not supported"):
            return False
    return explicit


def check_pbf_page(body):
    """Decode the ID and XY point of every returned FeatureCollectionPBuffer row."""
    oracle = runpy.run_path(str(HERE / "honua-performance/follow-up/mixed-http/oracles.py"))
    fields, varint = oracle["fields"], oracle["varint"]
    try:
        result = dict(fields(dict(fields(body))[2]))[1]
        header = dict(fields(result))
        require(header.get(7, 0) == 0 and not header.get(10) and not header.get(11), "expected XY point PBF")
        names = [dict(fields(v))[1] for k, v in fields(result) if k == 13]
        features = [v for k, v in fields(result) if k == 15]
        require(len(set(names)) == len(names) and b"id" in names and 0 < len(features) <= 100,
                "expected a non-empty PBF page with an ID field")
        seen = set()
        for feature in features:
            parts = list(fields(feature))
            attributes = [dict(fields(v)) for k, v in parts if k == 1]
            require(len(attributes) == len(names), "incomplete attributes")
            object_id = attributes[names.index(b"id")][6]
            require(type(object_id) is int and 0 < object_id < (1 << 63) and object_id not in seen, "invalid ID")
            seen.add(object_id)
            packed = dict(fields(dict(parts)[2]))[3]
            _, pos = varint(packed, 0)
            _, pos = varint(packed, pos)
            require(pos == len(packed), "expected two ordinates")
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ValueError("invalid PBF feature response") from exc


def support_gap(path, jobs, *, benchmarks=None):
    """Support receipts explain a missing comparison. They never count as timings."""
    receipt = unique_json(path.read_bytes(), "support receipt")
    job = jobs[receipt["job"]]
    require(job["id"] == "benchmark-geoservices-pbf", "unverified support gap family")
    scenarios = receipt["scenarios"]
    require(isinstance(scenarios, list) and scenarios and len(set(scenarios)) == len(scenarios)
            and set(scenarios) <= job["scenarios"].keys() and receipt["reason"].strip(), "invalid gap scope or reason")
    responses = receipt["responses"]
    require(responses.keys() == set(SERVERS), "need both support probes")
    failed = []
    inputs = []
    for server, probe in responses.items():
        response = (path.parent / probe["body"]).resolve()
        url = urlparse(probe["url"])
        require(response.is_relative_to(path.parent.resolve()) and response.stat().st_size
                and sha256(response) == probe["sha256"], "missing or modified support probe body")
        require(re.fullmatch("sha256:[0-9a-f]{64}", probe["image_id"]) and url.scheme in ("http", "https")
                and url.hostname, "invalid image or URL in support probe")
        status = probe["status"]
        require(type(status) is int and status in (200, 400, 405, 406, 415, 501), "inconclusive support probe status")
        prefix = "/rest/services/default" if server == "honua" else "/geoserver/gsr/services/geobench"
        require(url.path == f"{prefix}/FeatureServer/0/query", "wrong PBF query endpoint")
        params = parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
        require(params.get("f") == ["pbf"], "PBF probe must explicitly request f=pbf")
        require(params == {"f": ["pbf"], "where": ["1=1"], "outFields": ["*"], "returnGeometry": ["true"],
                           "resultRecordCount": ["100"], "inSR": ["4326"], "outSR": ["4326"],
                           "geometryType": ["esriGeometryEnvelope"], "spatialRel": ["esriSpatialRelIntersects"],
                           "geometry": ["139.5650,35.5650,139.8150,35.8150"]}, "wrong PBF probe window or page")
        inputs.append(probe["image_id"])
        media = probe["content_type"].partition(";")[0].lower().strip()
        body = response.read_bytes()
        if body.lstrip().startswith(b"{"):
            data = unique_json(body, "PBF response")
            require(media in ("", "application/json", "application/geo+json") and rejects_pbf_format(data),
                    "unverified PBF format rejection")
            failed.append(server)
            continue
        require(status == 200 and media in ("application/x-protobuf", "application/protobuf",
                                            "application/vnd.google.protobuf", "application/octet-stream"),
                "unverified PBF response")
        check_pbf_page(body)
    require(len(set(inputs)) == len(SERVERS), "support probes require distinct server images")
    require(len(failed) == 1, "expected one successful and one explicitly unsupported response")
    check_geoservices_deployment(benchmarks, [responses[s]["image_id"] for s in SERVERS], "PBF probe")
    return {"job": job["id"], "scenarios": scenarios,
            "reason": "The server explicitly rejected the PBF output format", "server": failed[0]}
