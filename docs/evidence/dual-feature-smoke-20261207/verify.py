"""Recheck raw campaign evidence and print the shareable two-version correctness receipt."""
import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from feature_evidence import point_records, report, summarize
from feature_geoserver import LEGACY_SORTING_REQUIREMENT, SORTING_CONFORMANCE

SCENARIOS = ["bbox-small", "bbox-medium", "equality", "mixed:vus:10"]
DATASET = "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276"
SHARED_IMAGES = {
    "honua": "sha256:7c8b0d91a3014f2f4fc1fd100e6d6b16ee39c0fdcf59419ef691e7f76be4de5a",
    "postgis": "sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f",
    "k6": "sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755",
}
GEOSERVER_IMAGES = {
    "3.0.1": "sha256:8e483fe8f774bedc815e114b5a6546fdf123e3a004ef18e3a4466bbd65ccdae1",
    "3.0.2": "sha256:08c9f71d5daaf597d73329b792236a205cbd4847bf434d19250ea96c0b735bb0",
}


def read(path):
    return json.loads(path.read_text())


def digest(value):
    encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def archive_completions(raw_path, output, version, server, scenario, phase, request_ids, summary):
    # Preserve one source-ordered semantic-validation counter per HTTP response, including drain.
    counts = {}
    drain = 0
    for event in point_records(raw_path):
        if event["type"] != "Point" or event["metric"] != "feature_validated_full":
            continue
        data = event["data"]
        tags = data["tags"]
        bucket, request = tags["phase"], tags["request"]
        check(data["value"] == 1 and tags["valid"] == "true" and request in request_ids
              and bucket in (phase, "drain"), "Unexpected semantic validation event")
        columns = [version, server, scenario, phase, bucket, request]
        output.write(("\t".join(columns) + "\n").encode())
        if bucket == phase:
            counts[request] = counts.get(request, 0) + 1
        else:
            drain += 1
    check(counts == summary["requests"] and drain == summary["counts"].get("drain", 0),
          "Full-validation events differ from valid HTTP completions")


def campaign(directory, version, events):
    manifest = read(directory / "campaign.json")
    attempts = read(directory / "attempts.json")
    snapshot = directory / "harness"
    snapshot_hashes = {str(p.relative_to(snapshot)): hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in snapshot.rglob("*") if p.is_file()}
    check(snapshot_hashes and snapshot_hashes == manifest["snapshot_sha256"], "Changed executable harness snapshot")
    checked = report(directory, manifest, attempts)
    check(checked["valid"] and not checked["publishable"], f"{version}: {checked['failures']}")
    expected = {"mode": "diagnostic", "corpus_key": "v1", "compression": "identity",
                "protocol": "ogc", "seed": 42, "honua_profile": "baseline", "smoke": True,
                "number_matched_policy": "Exact", "warmup": 2, "measurement": 3, "repetitions": 1,
                "scenarios": SCENARIOS, "validation_sample_rate": 1, "reuse_fixture": False}
    check(all(manifest.get(k) == v for k, v in expected.items()), "Unexpected settings")
    check(manifest["budget"] == {"cpus": 4, "memory_bytes": 4294967296, "source_connections": 6}
          and manifest["generator_budget"] == {"cpus": 8, "memory_bytes": 4294967296}, "Unexpected resources")
    check(manifest.get("test_kms") and not manifest.get("isolated_generator"), "Unexpected topology")
    check(sorted(a["server"] for a in attempts) == ["geoserver", "honua"], "Missing arm")
    order = ["honua", "geoserver"] if version == "3.0.1" else ["geoserver", "honua"]
    check(manifest["order"] == [order] and [a["server"] for a in attempts] == order, "Changed server order")
    result = {"harness": manifest["harness"], "harness_snapshot_sha256": digest(snapshot_hashes),
              "dataset_sha256": manifest["dataset_sha256"],
              "server_database_budget_each": manifest["budget"], "generator_budget": manifest["generator_budget"],
              "images": {k: v["id"] for k, v in manifest["images"].items()}, "order": manifest["order"][0],
              "arms": {}}
    check(result["dataset_sha256"] == DATASET
          and result["images"] == {**SHARED_IMAGES, "geoserver": GEOSERVER_IMAGES[version]}, "Fixture or product image drift")
    for attempt in attempts:
        server = attempt["server"]
        path = directory / attempt["id"]
        check(attempt["cleaned"] and not attempt["fairness_failures"], f"{version}/{server}: cleanup or fairness")
        oracle = read(path / "oracle.json")
        expected_by_id = {q["id"]: q["expected"] for q in oracle["requests"] + oracle["preflight_requests"]}
        preflight = read(path / "preflight-preflight.json")
        check({r["id"] for r in preflight} == set(expected_by_id)
              and all(r["failure"] is None for r in preflight), "Incomplete HTTP preflight")
        source = read(path / "source-query.json")
        arm = {"database_fingerprint": attempt["database_fingerprint"], "oracle_sha256": digest(expected_by_id),
               "expected_counts": {k: {"page": len(v["features"]), "matched": v["matched"]}
                                   for k, v in expected_by_id.items()},
               "preflight": attempt["response_contract"],
               "source_queries": {k: source[k] for k in ("feature_queries", "source_count_queries", "feature_relations")},
               "measurement": {}}
        check(set(source["feature_relations"]) == {"public.bench_points"}
              and source["feature_queries"] > 0 and source["source_count_queries"] > 0, "Insufficient source SQL")
        if server == "honua":
            arm["saved_source"] = read(path / "managed-source.json")
        else:
            plugins = read(path / "plugins.json")
            check(plugins["versions"] == {"gs-main": version, "gs-ogcapi-features": version}, "Mismatched JARs")
            jar_names = {f"{module}-{version}.jar" for module in plugins["versions"]}
            arm["jar_sha256"] = {Path(name).name: sha for sha, name in (line.split(None, 1) for line in plugins["sha256"])
                                 if Path(name).name in jar_names}
            service = read(path / "effective-service.json")
            check(set(arm["jar_sha256"]) == jar_names, "Missing JAR hash")
            check(service["sort_by"] is True and service["sorting_conformance"] in
                  (LEGACY_SORTING_REQUIREMENT, SORTING_CONFORMANCE), "Missing live sorting conformance")
            arm["sorting_conformance"] = service["sorting_conformance"]
        for scenario in SCENARIOS:
            row = {}
            for phase in ("warmup", "measurement"):
                name = f"{scenario}-{phase}.jsonl"
                raw = summarize(path / name, manifest[phase], phase)
                counts = raw["counts"]
                archive_completions(path / name, events, version, server, scenario, phase, expected_by_id, raw)
                check(not raw["failures"] and counts[phase] == counts["validated_full"], f"{server}/{scenario}/{phase}")
                row[phase] = {"verified": counts["validated_full"], "invalid": counts["invalid"],
                              "cancelled": counts["cancelled"], "drain": counts.get("drain", 0),
                              "by_request": raw["requests"], "raw_sha256": attempt["artifact_sha256"][f"{attempt['id']}/{name}"]}
            arm["measurement"][scenario] = row
        result["arms"][server] = arm
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gs301", type=Path)
    parser.add_argument("gs302", type=Path)
    parser.add_argument("--events", type=Path, required=True, help="write the exported gzip TSV of validated completions")
    args = parser.parse_args()
    with args.events.open("wb") as stream, gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as events:
        events.write(b"geoserver_version\tserver\tscenario\twindow\tphase\trequest\n")
        versions = {v: campaign(p, v, events) for v, p in [("3.0.1", args.gs301), ("3.0.2", args.gs302)]}
    for key in ("harness", "harness_snapshot_sha256", "dataset_sha256", "generator_budget", "server_database_budget_each"):
        check(versions["3.0.1"][key] == versions["3.0.2"][key], f"Changed {key}")
    for key in ("database_fingerprint", "oracle_sha256", "preflight"):
        check(len({digest(arm[key]) for item in versions.values() for arm in item["arms"].values()}) == 1, f"Changed {key}")
    print(json.dumps({"purpose": "Shared-host HTTP correctness smoke", "publishable": False, "campaigns": versions,
                      "events_sha256": hashlib.sha256(args.events.read_bytes()).hexdigest()},
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
