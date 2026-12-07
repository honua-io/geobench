"""Provision isolated bbox stacks and measure matched, fixed-concurrency k6 blocks."""
import argparse
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("feature_campaign", ROOT / "scripts/run-feature-campaign.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

IMAGES = {
    "honua": "sha256:9924b5755ff5c8ead80c6fe78c02a22a8da09712921929ea13b4d31b41a07f42",
    "geoserver": "sha256:8e483fe8f774bedc815e114b5a6546fdf123e3a004ef18e3a4466bbd65ccdae1",
    "postgis": "postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f",
    "k6": "grafana/k6@sha256:1f40432b1cbe7234e977f96c362c9bc550a2d2b583d014dd8669fe40d3e9e755",
}
DATA_SHA256 = "152549bbc9e9f65977dab2612d35f9cfeae39e1e9674f468e90071073175d276"
SHAPES = ("bbox-small", "bbox-medium")
ROLES = ("honua", "geoserver", "candidate")
HELPER = Path(__file__).resolve().parents[1] / "metadata/bbox_window.py"


def read(path):
    return json.loads(path.read_text())


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def stamp():
    return datetime.now(UTC).isoformat()


def k6_config(oracle, shape, phase, seconds, vus=10, sample_every=100):
    request, = [r for r in oracle["requests"] if r["id"] == shape]
    return {**oracle, "requests": [request], "preflight_requests": [], "protocol": "ogc",
            "duration": seconds, "drain": runner.DRAIN_SECONDS, "phase": phase, "scenario": shape,
            "vus": vus, "rate": None, "validation_sample_rate": sample_every, "compression": "identity",
            "require_exact_count": True}


def binding(path, db):
    data = runner.sql(db, """SELECT json_agg(row_to_json(b)) FROM (
        SELECT s.service_name,l.layer_id,l.table_schema,l.table_name,l.primary_key_column,
               l.geometry_column,l.storage_srid,l.geometry_type,d.provider_name,
               octet_length(d.connection_string_encrypted)>0 AS encrypted_connection_string,
               d.secret_ref IS NOT NULL AS external_secret_reference,d.encryption_key_version
        FROM honua.service_layers sl JOIN honua.layers l USING (layer_id)
        JOIN honua.services s USING (service_name) JOIN honua.data_connections d ON d.connection_id=s.connection_id
        WHERE l.table_schema='public' AND l.table_name='bench_points'
        ORDER BY s.service_name,l.layer_id) b""")
    if not data or len(data) != 1 or not data[0]["encrypted_connection_string"]:
        raise ValueError("Expected a registered source binding to public.bench_points")
    runner.write(path / "binding.json", data)


def image_identity(path, role, container):
    image = runner.inspect(container)["Image"]
    info = runner.inspect(image)
    receipt = {"id": image, "entrypoint": info["Config"]["Entrypoint"]}
    if role == "honua":
        labels = info["Config"]["Labels"]
        receipt.update(revision=labels["org.opencontainers.image.revision"],
                       version=labels["org.opencontainers.image.version"], compilation=labels["honua.runtime.compilation"],
                       layers=info["RootFS"]["Layers"])
        files = {}
        for name in ("Honua.Server.dll", "Honua.Hosting.dll", "Honua.Postgres.dll",
                     "Honua.Server.runtimeconfig.json", "Honua.Server.deps.json", "Npgsql.dll"):
            archive = subprocess.check_output(["docker", "cp", f"{container}:/candidate/{name}", "-"])
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar, tar.extractfile(name) as content:
                files[name] = hashlib.file_digest(content, "sha256").hexdigest()
        receipt["file_sha256"] = files
    else:
        checksums = runner.command("docker", "exec", container, "cat", "/opt/geobench-jars.sha256")
        files = {}
        for line in checksums.splitlines():
            checksum, jar = line.split(maxsplit=1)
            name = Path(jar).name
            if re.fullmatch(r"(gs-main|gs-ogcapi-features|gt-jdbc|gt-jdbc-postgis)-[0-9.]+\.jar", name):
                files[name] = checksum
        if len(files) != 4:
            raise ValueError("Expected four GeoServer and GeoTools versioned core/feature/JDBC jar hashes")
        receipt["file_sha256"] = files
    runner.write(path / "image.json", receipt)


def setup(state, args):
    server = args.server
    role = "geoserver" if server == "geoserver" else "honua"
    if server == "candidate" and not args.image:
        raise ValueError("Pass --image with the candidate's immutable image")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.project_prefix):
        raise ValueError("Project prefix must be lowercase alphanumerics and hyphens")
    if args.key_window_trial and role != "honua":
        raise ValueError("The key-window trial compares two Honua arms")
    owner = f"{args.project_prefix}-{server}"
    path = state / server
    if runner.command("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={owner}"):
        raise ValueError(f"Project {owner} already has containers")
    dataset = ROOT / "data/small/init.sql"
    if sha256(dataset) != DATA_SHA256:
        raise ValueError("The generated dataset must match the recorded v1 fingerprint")
    refs = {**IMAGES, role: args.image or IMAGES[role]}
    images = runner.resolve_images(SimpleNamespace(
        servers=[role], mode="diagnostic", **{f"{key}_image": ref for key, ref in refs.items()}))
    kms = runner.read_test_kms(args.project_prefix + "-kms", state / "kms.env") if role == "honua" else None
    config = runner.make_compose(owner, role, images, test_kms=kms)
    if args.key_window_trial and server == "candidate":
        config["services"][role]["environment"]["GEOBENCH_DIAGNOSTIC_KEY_WINDOW"] = "1"
    db_role = "postgis-" + role
    pg = config["services"][db_role]
    if pg["command"][-1] != "shared_preload_libraries=auto_explain":
        raise ValueError("Unexpected campaign database command")
    pg["command"][-1] = "shared_preload_libraries=pg_stat_statements,auto_explain"
    pg["command"] += ["-c", "pg_stat_statements.track_planning=on"]
    path.mkdir(parents=True)
    compose_file = path / "compose.json"
    runner.write(compose_file, config)
    compose = ["docker", "compose", "-p", owner, "-f", str(compose_file)]
    with (path / "provision.log").open("w") as log:
        runner.wait_ready(compose, role, log)
        ids = {name: runner.command(*compose, "ps", "-q", name) for name in (role, db_role, "k6")}
        runner.write(path / "runtime.json", runner.runtime_receipt(ids, images, "baseline"))
        if args.key_window_trial:
            switch = [v for v in runner.inspect(ids[role])["Config"]["Env"]
                      if v.partition("=")[0] == "GEOBENCH_DIAGNOSTIC_KEY_WINDOW"]
            if switch != (["GEOBENCH_DIAGNOSTIC_KEY_WINDOW=1"] if server == "candidate" else []):
                raise ValueError("Unexpected key-window switch on the running application")
            runner.write(path / "key-window.json", {"enabled": bool(switch)})
        image_identity(path, role, ids[role])
        port = runner.inspect(ids[role])["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"]
        base = "http://localhost:" + port
        app_env = config["services"][role]["environment"]
        admin = app_env["HONUA_ADMIN_PASSWORD"] if role == "honua" else app_env["GEOSERVER_ADMIN_PASSWORD"]
        env = {**os.environ, "COMPOSE_PROJECT_NAME": owner, "COMPOSE_FILE": str(compose_file), "HONUA_URL": base,
               "GS_URL": base, "HONUA_STORAGE_PROFILE": "source", "HONUA_RESTART_ON_VERIFY_FAIL": "0",
               "GEOBENCH_TESTS": "attribute-filter", "GEOBENCH_CORPUS": "v1", "GEOSERVER_MAX_CONNECTIONS": "6",
               "GEOSERVER_MIN_CONNECTIONS": "3", "GEOSERVER_PREPARED_STATEMENTS": "true",
               "GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS": "50"}
        env["HONUA_API_KEY" if role == "honua" else "GS_PASS"] = admin
        psql = ["docker", "exec", ids[db_role], "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                "-U", "geobench", "-d", "geobench", "-c"]
        runner.command(*psql, "CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        runner.write(path / "handoff.json", {"base": base, "project": owner, "role": role, "ids": ids, "admin": admin,
                     "db_user": "geobench", "db_name": "geobench", "db_password": pg["environment"]["POSTGRES_PASSWORD"]})
        subprocess.run(["bash", str(ROOT / "adapters" / role / "setup.sh")], env=env, cwd=ROOT,
                       stdout=log, stderr=subprocess.STDOUT, check=True, timeout=280)
        if role == "geoserver":
            runner.write(path / "effective-store.json", runner.geoserver_store(base, admin))
            runner.write(path / "effective-service.json", runner.geoserver_sorting(base, admin, configure=True))
        runner.command(*psql, "ANALYZE public.bench_points")
        database = runner.sql(ids[db_role], runner.DB_FINGERPRINT_SQL)
        if database["rows"] != 100000 or not database["analyzed"]:
            raise ValueError("Expected 100,000 analyzed points")
        runner.write(path / "database.json", database)
        if role == "honua":
            binding(path, ids[db_role])
        options = runner.command(*psql, """SELECT json_build_object('track',current_setting('pg_stat_statements.track'),
            'planning',current_setting('pg_stat_statements.track_planning'),
            'duration_log',current_setting('log_min_duration_statement'),
            'auto_explain',current_setting('auto_explain.log_min_duration'),'preload',current_setting('shared_preload_libraries'))""")
        runner.write(path / "db-options.json", json.loads(options))
        corpus = read(ROOT / runner.CORPORA["v1"])
        if args.key_window_trial:
            corpus["requests"].append({"id": "bbox-empty", "bbox": [0.0, 89.0, 1.0, 89.9]})
        expected = runner.oracle(corpus, lambda query: runner.sql(ids[db_role], query))
        for request in expected["requests"]:
            request["url"] = runner.request_url(role, "ogc", request, f"http://{role}:8080", expected["limit"], corpus=corpus)
        runner.write(path / "oracle.json", expected)
        probe = k6_config(expected, "bbox-small", "warmup", 1, vus=1, sample_every=1)
        request, = probe["requests"]
        if request["expected"]["matched"] != 35 or len(request["expected"]["features"]) != 35:
            raise ValueError("Unexpected narrow bbox oracle")
        url = urlsplit(request["url"])
        runner.write(path / "fixture.json", {"dataset_sha256": DATA_SHA256, "image": images[role]["id"],
                     "url": base + url.path + "?" + url.query, "request": request})
        runner.run_k6(ids, path, probe, "oracle-probe")
        print(f"{server} ready at {base}", flush=True)


def block(state, args, server, tag):
    path = state / "blocks" / tag
    path.mkdir(parents=True)
    arm = state / server
    handoff = read(arm / "handoff.json")
    role, ids = handoff["role"], handoff["ids"]
    db = ids[f"postgis-{role}"]
    oracle = read(arm / "oracle.json")
    warm_config = k6_config(oracle, args.shape, "warmup", args.warm_seconds, args.vus)
    print(tag, "warmup", stamp(), flush=True)
    warm, _ = runner.run_k6(ids, path, warm_config, "warmup")
    measure_config = k6_config(oracle, args.shape, "measurement", args.seconds, args.vus)
    helper = [sys.executable, str(args.snapshot_helper)]
    subprocess.run([*helper, "snapshot", db, path / "before.json"], check=True)
    start = stamp()
    print(tag, "measurement", start, flush=True)
    raw, checks = runner.run_k6(ids, path, measure_config, "measurement")
    end = stamp()
    kms = None
    if args.kms_container:
        observed = subprocess.check_output(
            ["docker", "logs", "--since", start, "--until", end, args.kms_container],
            stderr=subprocess.STDOUT, text=True)
        calls = re.findall(r"AWS kms\.Decrypt => (\d{3})\b", observed)
        if not calls or any(status != "200" for status in calls):
            raise ValueError(f"Missing or failed KMS Decrypt calls for {tag}")
        # The private container spans the setup GET, timed GETs, and drain.
        # Retain only matching calls, with no environment or credentials.
        records = [line for line in observed.splitlines() if "AWS kms.Decrypt => " in line]
        log = path / "kms-decrypt.log"
        log.write_text("\n".join(records) + "\n")
        kms = {"decrypt_calls": len(calls), "log_sha256": sha256(log)}
    subprocess.run([*helper, "snapshot", db, path / "after.json"], check=True)
    with (path / "sql-diff.json").open("x") as output:
        subprocess.run([*helper, "diff", path / "before.json", path / "after.json"], check=True, stdout=output)
    warmup = runner.summarize(warm, args.warm_seconds, "warmup")
    measured = runner.summarize(raw, args.seconds, "measurement")
    request, = measure_config["requests"]
    files = (raw, warm, path / "measurement-input.json", path / "before.json", path / "after.json")
    receipt = {
        "server": server, "role": role, "scenario": args.shape, "tag": tag,
        "image": read(arm / "fixture.json")["image"],
        "measurement_start_utc": start, "measurement_end_utc": end,
        "duration_seconds": args.seconds, "warmup_seconds": args.warm_seconds, "clients": args.vus,
        "database_preflights": 1, "sql_window_http_requests": 1 + measured["counts"]["completed"],
        "oracle": checks[0], "feature_count": request["expected"]["matched"],
        "warmup": warmup, "measurement": measured, "sha256": {p.name: sha256(p) for p in files},
    }
    if kms is not None:
        receipt["kms"] = kms
    runner.write(path / "summary.json", receipt)
    print(tag, "done", measured["http_req_duration_ms"], measured["throughput"], measured["counts"], flush=True)
    if warmup["failures"] or measured["failures"]:
        raise ValueError(f"Invalid warmup or measurement in {path}")


def measure(state, args):
    if args.first == args.second or min(args.pairs, args.vus, args.seconds, args.warm_seconds) < 1:
        raise ValueError("Specify different arms and positive pairs, clients and durations")
    if not re.fullmatch(r"[a-z0-9-]+", args.prefix) or not args.snapshot_helper.is_file():
        raise ValueError("Specify a valid block prefix and SQL snapshot helper")
    with open(runner.HOST_MEASUREMENT_LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for pair in range(1, args.pairs + 1):
            order = (args.first, args.second) if pair % 2 else (args.second, args.first)
            for server in order:
                block(state, args, server, f"{args.prefix}{pair}-{server}")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True,
                        help="New private experiment directory under this checkout's results/")
    commands = parser.add_subparsers(required=True)
    create = commands.add_parser("setup")
    create.set_defaults(run=setup)
    create.add_argument("server", choices=ROLES)
    create.add_argument("--project-prefix", required=True, help="Unique Docker prefix, also used for the KMS network")
    create.add_argument("--key-window-trial", action="store_true",
                        help="Add the polar control to both oracles and enable the SQL switch on candidate only")
    create.add_argument("--image", help="Immutable local or registry image reference for this arm")
    replay = commands.add_parser("measure")
    replay.set_defaults(run=measure)
    replay.add_argument("--first", choices=ROLES, default="honua")
    replay.add_argument("--second", choices=ROLES, default="geoserver")
    replay.add_argument("--prefix", default="pair")
    replay.add_argument("--pairs", type=int, default=3)
    replay.add_argument("--vus", type=int, default=10)
    replay.add_argument("--kms-container", help="Private LocalStack container dedicated to the measured arms")
    replay.add_argument("--seconds", type=int, default=30)
    replay.add_argument("--warm-seconds", type=int, default=30)
    replay.add_argument("--shape", choices=SHAPES, default="bbox-small")
    replay.add_argument("--snapshot-helper", type=Path, default=HELPER)
    args = parser.parse_args()
    state = args.state.resolve()
    if ROOT / "results" not in state.parents:
        parser.error("Choose a state directory beneath this checkout's results/ mounted by the load generator")
    args.run(state, args)


if __name__ == "__main__":
    main()
