"""Verify the 20 paired windows and export the compact, shareable evidence."""
import argparse
import hashlib
import importlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import experiment as exp
import report

sys.path.insert(0, str(exp.HELPER.parent))
bbox_window = importlib.import_module("bbox_window")


def check(value, message):
    if not value:
        raise ValueError(message)


def persist(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2) + "\n")


def canonical_hash(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def fixture(state, destination, arms=exp.ROLES, candidate_revision="9088a6cbedcf6f94dd2b17dbf0a7a41c18201ff3"):
    fingerprints = {}
    fixtures = {}
    images = {}
    runtimes = {}
    for arm in arms:
        source = state / arm
        target = destination / "arms" / arm
        target.mkdir(parents=True)
        files = ["database.json", "db-options.json", "oracle-probe-preflight.json"]
        files += ["effective-store.json", "effective-service.json"] if arm == "geoserver" else ["binding.json"]
        for name in files:
            shutil.copyfile(source / name, target / name)
        db = exp.read(target / "database.json")
        options = exp.read(target / "db-options.json")
        check(options == {"track": "top", "planning": "on", "duration_log": "-1", "auto_explain": "-1",
                          "preload": "pg_stat_statements,auto_explain"}, f"Unexpected SQL statistics on {arm}")
        runtime = exp.read(source / "runtime.json")
        runtime["docker_engine"].pop("ID", None)
        runtime["docker_engine"].pop("Name", None)
        runtimes[arm] = runtime
        check(all(v["memory"] == 4 * 1024**3 and v["cpus"] == 4 for k, v in runtime.items()
                  if k != "docker_engine"), f"Inconsistent configured resources on {arm}")
        if arm != "geoserver":
            required = {"Limits__Connections__AdaptiveConcurrencyEnabled=false",
                        "Limits__Connections__MaxConcurrentQueries=6", "Limits__Connections__MinConnectionPoolSize=3",
                        "Limits__Connections__MaxConnectionPoolSize=6", "Cache__ResponseCachingEnabled=false",
                        "Limits__Connections__AnonymousPressureAdmissionEnabled=false", "OgcFeatures__NumberMatchedPolicy=Exact"}
            check(runtime["honua"]["coreclr_mapped"] and required <= set(runtime["honua"]["environment"]),
                  f"Mismatch in JIT, database admission, exact counts or caching configuration on {arm}")
        else:
            store = exp.read(target / "effective-store.json")
            check([store[k] for k in ("min connections", "max connections", "preparedStatements",
                                       "Expose primary keys", "Loose bbox")] == ["3", "6", "true", "true", "false"],
                  "Unexpected GeoServer pool, prepared statements, key exposure or bbox semantics")
        persist(target / "runtime.json", runtime)
        fingerprints[arm] = db
        image = exp.read(source / "image.json")
        check(image["id"] == runtime["geoserver" if arm == "geoserver" else "honua"]["image"], f"Wrong image for {arm}")
        images[arm] = image
        oracle = exp.read(source / "oracle.json")
        shapes = {}
        for shape, matched, returned in (("bbox-small", 35, 35), ("bbox-medium", 7603, 100)):
            request, = [r for r in oracle["requests"] if r["id"] == shape]
            expected = request["expected"]
            ids = [feature["id"] for feature in expected["features"]]
            check(ids == sorted(set(ids)) and len(ids) == returned and expected["matched"] == matched,
                  f"Incorrect oracle on {arm}/{shape}")
            url = urlsplit(request["url"])
            shapes[shape] = {"matched": matched, "returned": returned, "bbox": request["bbox"], "ids": ids,
                             "expected_features_sha256": canonical_hash(expected["features"]),
                             "url_path_query": url.path + "?" + url.query}
        fixtures[arm] = {"dataset_sha256": exp.DATA_SHA256, "fields": oracle["fields"], "limit": oracle["limit"],
                         "comparison": shapes}
    check(len({canonical_hash(d) for d in fingerprints.values()}) == 1, "Database fingerprints differ")
    check(set(runtimes["honua"]["honua"]["environment"]) == set(runtimes["candidate"]["honua"]["environment"]),
          "Effective Honua settings differ")
    check(len({r["k6"]["image"] for r in runtimes.values()}) ==
          len({r["postgis-" + ("geoserver" if arm == "geoserver" else "honua")]["image"]
               for arm, r in runtimes.items()}) == 1, "Database or load-generator images differ")
    for shape in exp.SHAPES:
        check(len({entry["comparison"][shape]["expected_features_sha256"] for entry in fixtures.values()}) == 1,
              f"Independent PostGIS oracles disagree for {shape}")
    for arm, revision in (("honua", "99531f8e44a309934fee865534e728f8b60ea769"),
                          ("candidate", candidate_revision)):
        check(images[arm]["compilation"] == "jit" and images[arm]["revision"] == revision,
              f"Unexpected JIT image or source revision for {arm}")
    baseline, candidate = images["honua"], images["candidate"]
    check(baseline["entrypoint"] == candidate["entrypoint"], "Honua entrypoints differ")
    for name in ("Npgsql.dll", "Honua.Server.runtimeconfig.json", "Honua.Server.deps.json"):
        check(baseline["file_sha256"][name] == candidate["file_sha256"][name], f"Dependency differs: {name}")
    persist(destination / "images.json", images)
    persist(destination / "fixtures.json", fixtures)


def native_samples(raw, phase, shape):
    count = 0
    with raw.open("rb") as rows:
        for line in rows:
            if b'"feature_http_req_duration"' not in line:
                continue
            sample = json.loads(line)
            if sample["type"] != "Point" or sample["metric"] != "feature_http_req_duration":
                continue
            tags = sample["data"]["tags"]
            check(tags["phase"] == phase and tags["request"] == shape and tags["valid"] == "true",
                  f"Unexpected native HTTP duration tags in {raw}")
            count += 1
    return count


def verify_block(path, arm, shape, oracle, target, *, clients=10, seconds=30, warm_seconds=30):
    result = exp.read(path / "summary.json")
    check(result["image"] == exp.read(path.parents[1] / arm / "image.json")["id"], f"Wrong image at {path}")
    check((result["server"], result["scenario"], result["tag"], result["clients"], result["duration_seconds"],
           result["warmup_seconds"], result["database_preflights"]) == (arm, shape, path.name, clients, seconds, warm_seconds, 1),
          f"Wrong block settings at {path}")
    check(set(result["sha256"]) == {"measurement.jsonl", "warmup.jsonl", "measurement-input.json",
                                    "before.json", "after.json"}, f"Missing hashes for {path.name}")
    for name, sha in result["sha256"].items():
        check(exp.sha256(path / name) == sha, f"{path / name} changed since capture")
    samples = {}
    for phase in ("warmup", "measurement"):
        conf = exp.read(path / (phase + "-input.json"))
        duration = seconds if phase == "measurement" else warm_seconds
        expected = exp.k6_config(oracle, shape, phase, duration, clients)
        check(conf == expected, f"Actual k6 input differs from independently derived fixture at {path}/{phase}")
        probe, = exp.read(path / (phase + "-preflight.json"))
        check(probe == {"id": shape, "failure": None, "countMetadata": "number", "encoding": "identity"},
              f"Unexpected preflight at {path}/{phase}")
        if phase == "measurement":
            request, = conf["requests"]
            check(result["oracle"] == probe and result["feature_count"] == request["expected"]["matched"],
                  f"Incorrect reported oracle for {path.name}")
        summary = result[phase]
        check(summary == exp.runner.summarize(path / (phase + ".jsonl"), duration, phase),
              f"Archived {phase} summary differs from raw k6 at {path}")
        count = summary["counts"]
        samples[phase] = native_samples(path / (phase + ".jsonl"), phase, shape)
        check(0 < samples[phase] <= count[phase], f"Unexpected native HTTP sample count for {path}/{phase}")
        check(summary["requests"] == {shape: count[phase]} and not summary["failures"] and
              count["completed"] == count["started"] == count[phase] + count["drain"] and
              count["invalid"] == count["cancelled"] == count.get("dropped", 0) == 0 and count["validated_full"] > 0,
              f"Invalid or mixed requests in {path}/{phase}")
    check(result["sql_window_http_requests"] == result["measurement"]["counts"]["completed"] + 1,
          f"Incorrect SQL window denominator for {path.name}")
    sql = exp.read(path / "sql-diff.json")
    check(sql == bbox_window.difference(exp.read(path / "before.json"), exp.read(path / "after.json")),
          f"SQL deltas disagree with raw statement counters for {path.name}")
    check(sql["source_page"]["calls"] == result["sql_window_http_requests"],
          f"Source page calls differ from measured GETs in {path.name}")
    target.mkdir(parents=True)
    # k6 omits negative or nonfinite native timings before emitting this metric.
    verified_files = ("warmup-input.json", "warmup-preflight.json", "measurement-preflight.json", "sql-diff.json")
    persist(target / "summary.json", {
        **result, "native_http_duration_samples": samples,
        "verification_sha256": {name: exp.sha256(path / name) for name in verified_files},
    })
    shutil.copyfile(path / "sql-diff.json", target / "sql-diff.json")


def export(state, output):
    fixture(state, output)
    tags = []
    last_end = ""
    for prefix, other, shape, pairs in (("pair", "geoserver", "bbox-small", 3),
                                        ("medium", "geoserver", "bbox-medium", 1),
                                        ("change", "candidate", "bbox-small", 3),
                                        ("mediumchange", "candidate", "bbox-medium", 3)):
        for number in range(1, pairs + 1):
            arms = ("honua", other) if number % 2 else (other, "honua")
            for arm in arms:
                tag = f"{prefix}{number}-{arm}"
                verify_block(state / "blocks" / tag, arm, shape, exp.read(state / arm / "oracle.json"),
                             output / "blocks" / tag)
                summary = exp.read(output / "blocks" / tag / "summary.json")
                check(last_end < summary["measurement_start_utc"] < summary["measurement_end_utc"],
                      f"Out-of-order block {tag}")
                last_end = summary["measurement_end_utc"]
                tags.append(tag)
    check(set(tags) == {p.name for p in (state / "blocks").iterdir()}, "Unexpected or missing window")
    persist(output / "order.json", tags)
    (output / "README.md").write_text(report.report(output))


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--state", type=Path, required=True)
    args.add_argument("--output", type=Path, required=True, help="New directory")
    opt = args.parse_args()
    opt.output.parent.mkdir(parents=True, exist_ok=True)
    if opt.output.exists():
        args.error(f"Output already exists: {opt.output}")
    with tempfile.TemporaryDirectory(dir=opt.output.parent) as staging:
        evidence = Path(staging) / "evidence"
        export(opt.state, evidence)
        evidence.rename(opt.output)


if __name__ == "__main__":
    main()
