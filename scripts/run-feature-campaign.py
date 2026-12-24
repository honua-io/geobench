#!/usr/bin/env python3
"""Oracle-validated, paired source-backed 100K-point campaigns."""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import platform
import random
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from error_budget import BUDGET_KEY, MAX_EXPLICIT_ERROR_RATE
from feature_contract import (
    ARRIVAL_RATES,
    BUDGET,
    CACHE_ASSISTED_PROFILES,
    COMPRESSION_POLICIES,
    CONCURRENCY,
    CORPORA,
    DEFAULT_VALIDATION_SAMPLE_RATE,
    DRAIN_SECONDS,
    GEOSERVER_EXTRA_JAVA_OPTS,
    GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS,
    GSR_CAPTURE_MAX_BYTES,
    HONUA_PROFILES,
    MODES,
    NUMBER_MATCHED_POLICIES,
    fingerprint,
    generator_budget,
    immutable_image,
    oracle,
    protocol_corpus,
    request_url,
    requires_exact_count,
    validate_plugin_jars,
    validation_sample_rate,
)
from feature_error_budget import over_budget
from feature_evidence import (
    BALANCED_DESIGN,
    HOST_MEASUREMENT_LOCK,
    MIXED_VALIDATION_DESIGN,
    balanced_calibration,
    calibration_failures,
    completed_attempt,
    mixed_validation_offset,
    record_invalid_windows,
    report,
    summarize,  # noqa: F401 - Re-exported for the bbox follow-up scripts.
    summarize_phase,
    summarize_window,
)
from feature_geoserver import geoserver_sorting
from feature_managed_kms import (
    inspected_kms_binding,
    kms_binding,
    kms_compose_environment,
    managed_source_sql,
    require_managed_source,
)
from feature_runtime import (
    DB_FINGERPRINT_SQL,
    LABEL,
    Observer,
    cleanup,
    command,
    db_fingerprint_sql,
    inspect,
    local_observer_placement,
    owned_ids,
    read_process_file,
    sql,
    validate_ogc_work_mem,
)
from feature_sql_evidence import (
    record_source_oids,
    source_trace_options,
    validate_source_trace,
)
from generator_ssh import cleanup_generator, copy_verified, scp_base_args, ssh_base_args
from geoserver_logging import geoserver_logging, require_geoserver_logging_env
from geoserver_runtime import runtime_jars
from honua_runtime import coreclr_mapped, require_audit_chain_key
from sql_tracing import psql, traced_statements

ROOT = Path(__file__).resolve().parents[1]
CONTROL_HOSTS = ("localhost", "host.docker.internal")
TRACK_ACTIVITY_QUERY_BYTES = 16 * 1024
GSR_K6_MAX_BYTES = 32 * 1024**2


def write(path, data):
    temp = Path(str(path) + ".tmp")
    temp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    temp.replace(path)


def source_fingerprint():
    paths = command("git", "ls-files", "--cached", "--others", "--exclude-standard", cwd=ROOT).splitlines()
    return fingerprint({path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
                        for path in paths if (ROOT / path).is_file()})


def tree_hashes(directory, *, relative_to=None):
    hashes = {}
    for path in directory.rglob("*"):
        if path.is_file():
            with path.open("rb") as stream:
                hashes[str(path.relative_to(relative_to or directory))] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashes


def capture_container_log(path, identity):
    """Retain raw stdout and stderr, promoting only a complete Docker log."""
    partial = path.with_name(path.name + ".partial")
    args = ["docker", "logs", identity]
    with partial.open("xb") as output, subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        try:
            shutil.copyfileobj(process.stdout, output, length=1024 * 1024)
        except BaseException:
            # A failed local write must not leave Docker blocked on a full pipe.
            process.kill()
            raise
        if status := process.wait():
            raise subprocess.CalledProcessError(status, args)
        output.flush()
        os.fsync(output.fileno())
    partial.replace(path)


def verify_snapshot(directory, manifest):
    if tree_hashes(directory / "harness") != manifest.get("snapshot_sha256"):
        raise ValueError("Archived harness snapshot is missing or has changed")


def docker_engine_identity():
    engine = json.loads(command("docker", "info", "--format", "{{json .}}"))
    keys = ("ID", "Name", "OperatingSystem", "OSType", "Architecture", "KernelVersion",
            "NCPU", "MemTotal", "ServerVersion", "CgroupDriver", "CgroupVersion")
    if any(not engine.get(key) for key in keys) or any(type(engine[key]) is not int or engine[key] <= 0 for key in ("NCPU", "MemTotal")):
        raise ValueError("Missing Docker engine identity/resource evidence")
    # Select explicitly: docker info can also contain proxy URLs with credentials.
    return {key: engine[key] for key in keys}


def host_identity():
    cpu = Path('/proc/cpuinfo').read_text().split("\n\n", 1)[0]
    stable_cpu = [line for line in cpu.splitlines() if line.startswith(("vendor_id", "model name", "cpu family", "model\t", "stepping"))]
    return {"node": platform.node(), "platform": platform.platform(), "logical_cpus": os.cpu_count(),
            "cpu": stable_cpu, "memory_total": Path('/proc/meminfo').read_text().splitlines()[0],
            "docker_engine": docker_engine_identity(), **local_observer_placement()}


def resolve_images(args):
    images = {}
    for key in (*args.servers, "postgis", "k6"):
        value = getattr(args, key + "_image")
        if not immutable_image(value):
            raise ValueError(f"{key} image must be pinned by digest (registry@sha256 or local sha256 ID)")
        image = json.loads(command("docker", "image", "inspect", value))[0]
        images[key] = {"reference": value, "id": image["Id"], "digests": image.get("RepoDigests", []), "architecture": image["Architecture"], "os": image["Os"],
                       "labels": image.get("Config", {}).get("Labels", {}) or {}}
    if args.mode == "comparison":
        labels = images["honua"]["labels"]
        if labels.get("honua.runtime.compilation") != "native-aot" or not labels.get("org.opencontainers.image.revision"):
            raise ValueError("Comparison requires a revision-labelled production Honua Native AOT image")
    return images


def read_test_kms(network, env_file):
    """Read the local emulator settings emitted by Honua's start-test-kms.sh."""
    if network is None and env_file is None:
        return None
    if not env_file or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", network or ""):
        raise ValueError("Specify both a private Docker --test-kms-network and --test-kms-env")
    env = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
    fixed = {"AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
             "Operations__SecretChannel__KeyRingProvider": "AwsKms"}
    ring = "Operations__SecretChannel__AwsKmsKeyArn"
    connection = "Operations__SecretChannel__AwsKmsConnectionKeyArn"
    arn = r"arn:aws:kms:us-east-1:000000000000:key/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    if (set(env) != set(fixed) | {ring, connection, "AWS_ENDPOINT_URL_KMS"}
            or any(env[key] != value for key, value in fixed.items())
            or not re.fullmatch(r"http://[a-z0-9][a-z0-9-]*:4566", env["AWS_ENDPOINT_URL_KMS"])
            or not all(re.fullmatch(arn, env[key]) for key in (ring, connection))
            or env[ring] == env[connection]):
        raise ValueError("Expected a disposable local KMS with two distinct emulator keys")
    return {"network": network, "environment": env}


def make_compose(owner, server, images, honua_profile="baseline", generator_cpus=BUDGET["cpus"],
                 control_host="localhost", sut_bind_ip="127.0.0.1", extra_allowed_host=None,
                 number_matched_policy="Exact", corpus_key="v1", test_kms=None, managed_kms=None,
                 protocol="ogc", v2_ogc_work_mem_mib=None):
    load_budget = generator_budget(generator_cpus)
    if v2_ogc_work_mem_mib is not None and (type(v2_ogc_work_mem_mib) is not int or v2_ogc_work_mem_mib != 16
                                           or corpus_key != "v2" or protocol != "ogc"):
        raise ValueError("Only OGC v2 supports the 16 MiB work_mem profile")
    if control_host not in CONTROL_HOSTS:
        raise ValueError(f"Unknown control host: {control_host}")
    if honua_profile not in HONUA_PROFILES:
        raise ValueError(f"Unknown Honua profile: {honua_profile}")
    if number_matched_policy not in NUMBER_MATCHED_POLICIES:
        raise ValueError(f"Unknown number-matched policy: {number_matched_policy}")
    env = {**os.environ, **{key.upper() + "_IMAGE": value["reference"] for key, value in images.items()},
           "GEOBENCH_AUDIT_CHAIN_KEY": "",
           "HONUA_ADAPTIVE_ADMISSION_ENABLED": "false", "HONUA_ANONYMOUS_PRESSURE_ADMISSION_ENABLED": "false",
           "HONUA_MAX_CONCURRENT_QUERIES": "6",
           "HONUA_MAX_CONNECTION_POOL_SIZE": "6", "HONUA_MIN_CONNECTION_POOL_SIZE": "3",
           "GEOSERVER_EXTRA_JAVA_OPTS": GEOSERVER_EXTRA_JAVA_OPTS,
           "POSTGIS_LOG_MIN_DURATION_STATEMENT": "-1"}
    original = json.loads(command("docker", "compose", "-f", str(ROOT / "docker-compose.yml"),
                                  "--profile", server, "config", "--format", "json", env=env, cwd=ROOT))
    services = {key: original["services"][key] for key in (server, "postgis-" + server, "k6")}
    labels = {LABEL: owner}
    for name, service in services.items():
        service.pop("profiles", None)
        service.pop("ports", None)
        service["labels"] = labels
        service["networks"] = {"default": {"aliases": [name]}}
        service["pull_policy"] = "never"
        budget = load_budget if name == "k6" else BUDGET
        service["deploy"] = {"resources": {"limits": {"cpus": str(budget["cpus"]), "memory": str(budget["memory_bytes"])}}}
        if name == server:
            service["ports"] = [{"target": 8080, "host_ip": sut_bind_ip, "published": "0", "protocol": "tcp"}]
        if name.startswith("postgis-"):
            # auto_explain defaults to silent (-1); the traced preflight window enables it
            # with ALTER SYSTEM, which a command-line value would override.
            service["command"] = ["postgres", "-c", "max_connections=200",
                                  "-c", f"track_activity_query_size={TRACK_ACTIVITY_QUERY_BYTES}",
                                  "-c", "shared_preload_libraries=auto_explain"]
            if corpus_key == "v2":
                # The 1M-row fixture includes hundreds of millions of vertices.
                # Keep the TCP readiness probe, but allow time for COPY and indexing.
                service["healthcheck"]["retries"] = 330
                if protocol == "ogc":
                    # Parallel scans of the complex fixture exhaust Docker's
                    # default 64 MiB /dev/shm. The same 4 GiB cgroup cap applies.
                    service["shm_size"] = 1024 ** 3
                    if v2_ogc_work_mem_mib is not None:
                        service["command"].extend(["-c", f"work_mem={v2_ogc_work_mem_mib}MB"])
                # Keep 01-init.sql (bench_points) so both adapters' base layer and
                # sequential collection/GSR IDs stay intact, and mount complex tables as 02-complex.sql.
                volumes = list(service.get("volumes", []))
                if not any(isinstance(v, dict) and v.get("target") == "/docker-entrypoint-initdb.d/02-complex.sql" for v in volumes):
                    volumes.append({
                        "type": "bind",
                        "source": str(ROOT / "data/complex/init.sql"),
                        "target": "/docker-entrypoint-initdb.d/02-complex.sql",
                        "read_only": True,
                    })
                service["volumes"] = volumes
        if name == "k6":
            service["user"] = f"{os.getuid()}:{os.getgid()}"
    networks = {"default": {"labels": labels}}
    if server == "geoserver":
        # Set these after interpolation, since Compose's :- default replaces an empty list.
        services[server]["environment"].update({
            "INSTALL_EXTENSIONS": "false", "STABLE_EXTENSIONS": "", "COMMUNITY_EXTENSIONS": "",
        })
    if server == "geoserver" and corpus_key == "raster":
        # The renderer can fail while clearing concurrent GetFeatureInfo layers.
        # Use GeoServer's bounding-box path with a three-pixel hit radius.
        services[server]["environment"]["EXTRA_JAVA_OPTS"] = (
            GEOSERVER_EXTRA_JAVA_OPTS
            + " -Dorg.geoserver.wms.featureinfo.render.enabled=false"
            + " -Dorg.geoserver.wms.featureinfo.minBuffer=3"
        )
    # Compare the same exact count-metadata policy unless OmitWhenExpensive is explicitly selected.
    if server == "honua":
        # Record only the placeholder in the manifest and per-attempt Compose files.
        services[server]["environment"]["AuditLog__ChainVerification__Key"] = "${GEOBENCH_AUDIT_CHAIN_KEY:-}"
        services[server]["environment"]["OgcFeatures__NumberMatchedPolicy"] = number_matched_policy
        if corpus_key == "v2":
            # Layer publication takes an initial snapshot even in source mode.
            # Extend only this untimed setup operation for the complex fixture.
            services[server]["environment"]["LayerPublishing__MaterializationTimeoutSeconds"] = "1200"
        if corpus_key == "raster":
            # Queue up to the largest WMS client population instead of
            # immediately returning an exception document under contention.
            services[server]["environment"].update({
                "Limits__HeavyWork__MaxQueuedOperations": "100",
                "Limits__HeavyWork__AcquireTimeoutMs": "30000",
            })
        # Owned, isolated databases use production connection reset behavior.
        services[server]["environment"]["HONUA_TEST_SCHEMA_HEADERS"] = "false"
        service = services[server]
        if managed_kms and test_kms:
            raise ValueError("Select one Honua KMS provider per campaign")
        if managed_kms:
            service["environment"].update(kms_compose_environment(managed_kms))
        if test_kms:
            networks["test-kms"] = {"external": True, "name": test_kms["network"]}
            service["networks"]["test-kms"] = {}
            service["environment"].update(test_kms["environment"])
        if test_kms or managed_kms:
            service["environment"].pop("Operations__SecretChannel__KeyRingSecret", None)
            service["environment"].pop("GEOBENCH_OPERATION_KEYRING_SECRET", None)
            storage = "/var/lib/honua/storage"
            service["environment"]["FileStorage__LocalStorage__BasePath"] = storage
            uid, _, gid = service.get("user", "1001:1001").partition(":")
            service.setdefault("tmpfs", []).append(f"{storage}:uid={uid},gid={gid or uid},mode=0700")
        next_host_index = 2
        seen_hosts = {"localhost", "honua"}
        for host in ([control_host] if control_host == "host.docker.internal" else []) + (
            list(extra_allowed_host) if isinstance(extra_allowed_host, (list, tuple, set))
            else ([extra_allowed_host] if extra_allowed_host else [])
        ):
            if host and host not in seen_hosts:
                services[server]["environment"][f"HostValidation__AllowedHosts__{next_host_index}"] = host
                seen_hosts.add(host)
                next_host_index += 1
        services[server]["environment"].update(HONUA_PROFILES[honua_profile])
    return {"services": services,
            "volumes": {f"pgdata-{server}": {"labels": labels}},
            "networks": networks}


def record_resources(owner):
    return {kind: owned_ids(owner, kind) for kind in ("container", "volume", "network")}


def runtime_receipt(ids, images, honua_profile=None, generator_cpus=BUDGET["cpus"], managed_kms=None):
    load_budget = generator_budget(generator_cpus)
    if honua_profile is not None and honua_profile not in HONUA_PROFILES:
        raise ValueError(f"Unknown Honua profile: {honua_profile}")
    # Capture only profile-owned keys: other Database values may contain secrets.
    planner_keys = {key for options in HONUA_PROFILES.values() for key in options}
    result = {"docker_engine": docker_engine_identity(), **local_observer_placement()}
    for name, identity in ids.items():
        info = inspect(identity)
        if name == "geoserver":
            require_geoserver_logging_env(info["Config"].get("Env"))
        role = "postgis" if name.startswith("postgis-") else name
        result[name] = {"container": identity, "image": info["Image"],
                        "cpus": info["HostConfig"]["NanoCpus"] / 1e9,
                        "memory": info["HostConfig"]["Memory"],
                        "environment": [e for e in info["Config"].get("Env", [])
                                        if e.partition("=")[0] in planner_keys or e.startswith(("Limits__", "Cache__", "OgcFeatures__", "EXTRA_JAVA_OPTS=", "JAVA_OPTS=", "INSTALL_EXTENSIONS=", "STABLE_EXTENSIONS=", "COMMUNITY_EXTENSIONS=", "ASPNETCORE_ENVIRONMENT=", "HONUA_TEST_SCHEMA_HEADERS=", "HostValidation__AllowedHosts__"))]}
        if info["HostConfig"].get("CpusetCpus"):
            result[name]["cpuset"] = info["HostConfig"]["CpusetCpus"]
        if name == "honua":
            require_audit_chain_key(info["Config"].get("Env") or ())
            if managed_kms:
                result[name]["managed_kms"] = inspected_kms_binding(info["Config"]["Env"], managed_kms)
            schema_entries = [e for e in result[name]["environment"]
                              if e.partition("=")[0] == "HONUA_TEST_SCHEMA_HEADERS"]
            if schema_entries != ["HONUA_TEST_SCHEMA_HEADERS=false"]:
                raise ValueError("Honua test-schema configuration drift: production setting required")
            planner_entries = [e.split("=", 1) for e in result[name]["environment"]
                               if e.partition("=")[0] in planner_keys]
            if honua_profile is not None and (len(planner_entries) != len(dict(planner_entries)) or
                    dict(planner_entries) != HONUA_PROFILES[honua_profile]):
                raise ValueError(f"Honua planner configuration drift: {honua_profile}")
            helper = images.get("postgis", {}).get("id")
            result[name]["coreclr_mapped"] = coreclr_mapped(identity, helper, images[role]["labels"])
            result[name]["command"] = read_process_file(identity, "/proc/1/cmdline", helper).replace("\x00", " ").strip()
        budget = load_budget if name == "k6" else BUDGET
        if info["Image"] != images[role]["id"] or result[name]["cpus"] != budget["cpus"] or result[name]["memory"] != budget["memory_bytes"]:
            raise ValueError(f"Runtime image/resource drift: {name}")
    return result


def geoserver_store(base, password):
    request = Request(base + "/geoserver/rest/workspaces/geobench/datastores/postgis.json",
                      headers={"Authorization": "Basic " + base64.b64encode(("admin:" + password).encode()).decode()})
    with urlopen(request, timeout=30) as response:
        entries = json.load(response)["dataStore"]["connectionParameters"]["entry"]
    params = {entry["@key"]: entry["$"] for entry in entries}
    if int(params.get("max connections", 0)) != BUDGET["source_connections"] or int(params.get("min connections", -1)) != 3:
        raise ValueError("GeoServer effective source pool differs from bounded profile")
    if str(params.get("Expose primary keys", "")).lower() != "true":
        raise ValueError("GeoServer must expose the id property for explicit query ordering")
    if str(params.get("Loose bbox", "")).lower() != "false":
        raise ValueError("GeoServer must keep Loose bbox disabled for exact boundary parity")
    if str(params.get("preparedStatements", "")).lower() != "true":
        raise ValueError("GeoServer must enable JDBC preparedStatements for baseline parity")
    if int(params.get("Max open prepared statements", 0)) != GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS:
        raise ValueError("GeoServer Max open prepared statements differs from baseline profile")
    return {key: value for key, value in params.items() if key not in {"passwd", "password", "user"}}


def response_contract(protocol, checks):
    """Compare semantics across renderers, keeping the actual images in each preflight receipt."""
    result = []
    for row in checks:
        # Each server may pick its own features at the limit of a lookup. The oracle judges them.
        excluded = {"failure", "feature_ids"}
        if protocol == "wms" and row.get("operation") == "GetMap":
            excluded.update({"png", "sha256"})
        result.append({key: value for key, value in row.items() if key not in excluded})
    return result


def preflight_results(log):
    for line in log.splitlines():
        # k6 JSON console output keeps messages machine-readable.
        try:
            message = json.loads(line).get("msg", "")
        except (ValueError, AttributeError):
            continue
        if message.startswith("PREFLIGHT "):
            return json.loads(message[len("PREFLIGHT "):])
    raise ValueError("Missing semantic preflight receipt")


def k6_script_files(protocol):
    if protocol == "wms":
        return ["raster-campaign.js", "feature-lookup.js", "explicit-errors.js", "raster-helpers.js", "helpers.js", "point-counts.js", "deterministic.js"]
    return ["feature-campaign.js", "feature-validation.js", "explicit-errors.js"]


def share_expected_values(directory, config):
    """Store bulky v2 geometry oracles once per fixture, separately from run parameters."""
    values = []
    for request in config["requests"] + config["preflight_requests"]:
        request["expected_index"] = len(values)
        request["expected_count"] = len(request["expected"]["features"])
        values.append(request.pop("expected"))
    config["expected_file"] = "oracle-values.json"
    with (directory / config["expected_file"]).open("w") as stream:
        json.dump(values, stream, allow_nan=False, separators=(",", ":"))


class NoGsrRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def capture_gsr_page(directory, config):
    """Spool a diagnostic page to disk before k6 allocates its JavaScript objects."""
    first = config["requests"][0]
    write(directory / "preflight-input.json", config)
    # Match the identity-encoded k6 preflight, including redirects: 0.
    request = Request(first["url"], headers={"Accept": "application/geo+json, application/json",
                                            "Accept-Encoding": "identity"})
    opener = build_opener(NoGsrRedirects)
    size = 0
    with opener.open(request, timeout=120) as response, (directory / "gsr-page.body").open("wb") as output:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > GSR_CAPTURE_MAX_BYTES:
                raise ValueError(f"GSR diagnostic capture exceeded {GSR_CAPTURE_MAX_BYTES} bytes")
            output.write(chunk)
        receipt = {"url": response.geturl(), "status": response.status, "bytes": size,
                   "time": datetime.now(UTC).isoformat(), "encoding": response.headers.get("Content-Encoding", "identity")}
    write(directory / "gsr-page.json", receipt)
    # A size guard alone cannot prove a page violation. The archive verifier
    # must decode the complete captured response and count actual features.
    if size > GSR_K6_MAX_BYTES:
        raise ValueError("GSR page retained for offline validation before k6")


def run_remote_k6(remote, k6_image, load_budget, tests_dir, directory, config, name, *, verify_transfer=False):
    """Execute pinned k6 on a dedicated same-VPC generator VM over SSH."""
    config_file = directory / (name + "-input.json")
    output = directory / (name + ".jsonl")
    recording = (config.get("record_invalid_windows") is True and config["protocol"] == "ogc"
                 and name.endswith(("-warmup", "-measurement")))
    gsr_window = config.get("protocol") == "gsr" and name.endswith(("-warmup", "-measurement"))
    # Verify every transfer, but keep the replay format for windows without status receipts.
    write_status = verify_transfer or recording or config.get("protocol") == "wms" or gsr_window
    status_path = directory / (name + "-status.json")
    log_file = directory / (name + ".log")
    preflight_path = directory / (name + "-preflight.json")
    gaps_path = directory / "coverage-gaps.json"
    # A failed preflight may leave only its log or diagnostics. GSR page
    # capture intentionally prepares the input file before calling k6.
    for path in (output, status_path, log_file, preflight_path, gaps_path):
        if path.exists() or path.is_symlink():
            raise ValueError(f"{name}: refusing to replace existing {path.name}")
    write(config_file, config)
    host = remote["generator_host"]
    container = f"geobench-remote-{uuid.uuid4().hex}"
    work_dir = f"/tmp/{container}"
    ssh = [*ssh_base_args(remote), host]
    scp = scp_base_args(remote)
    scripts = k6_script_files(config.get("protocol", "ogc"))
    entry_script = f"/tests/{scripts[0]}"
    pending = None
    successful = False
    subprocess.run([*ssh, f"mkdir -m 700 {work_dir}"], check=True, timeout=30)
    try:
        subprocess.run([*ssh, f"mkdir {work_dir}/tests {work_dir}/results"], check=True, timeout=30)
        subprocess.run([*scp, *[str(tests_dir / fname) for fname in scripts],
                        f"{host}:{work_dir}/tests/"], check=True, timeout=60)
        if config.get("expected_file"):
            subprocess.run([*scp, str(directory / config["expected_file"]), f"{host}:{work_dir}/results/"],
                           check=True, timeout=120)
        subprocess.run([*scp, str(config_file), f"{host}:{work_dir}/results/{config_file.name}"], check=True, timeout=60)
        docker_cmd = " ".join([
            "docker", "run", "--rm", "--pull=never", "--name", container,
            "--user", '"$(id -u):$(id -g)"',
            f"--cpus={int(load_budget['cpus'])}",
            f"--memory={int(load_budget['memory_bytes'])}",
            "-v", shlex.quote(f"{work_dir}/tests:/tests:ro"),
            "-v", shlex.quote(f"{work_dir}/results:/results"),
            shlex.quote(k6_image),
            "run", "--quiet", "--log-format", "json",
            "--out", shlex.quote(f"json=/results/{output.name}"),
            "--env", shlex.quote(f"CAMPAIGN_INPUT=/results/{config_file.name}"),
            entry_script,
        ])
        with log_file.open("x") as log:
            pending = output
            process = subprocess.run([*ssh, docker_cmd], check=False, stdout=log, stderr=subprocess.STDOUT,
                                     timeout=config["duration"] + DRAIN_SECONDS + 180)
        transfer_error = None
        try:
            digest = copy_verified(ssh, scp, f"{work_dir}/results/{output.name}", output,
                                   k6_status=process.returncode)
            pending = None
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            # Failed preflights may have a diagnostic receipt in the log but no stream.
            transfer_error = exc
        checks = preflight_results(log_file.read_text())
        write(preflight_path, checks)
        expected_ids = {r["id"] for r in config["requests"] + config.get("preflight_requests", [])}
        observed_ids = [row["id"] for row in checks]
        if set(observed_ids) != expected_ids or len(observed_ids) != len(expected_ids):
            raise ValueError(f"{name}: incomplete or duplicated semantic preflight receipt")
        if write_status and transfer_error is None:
            write(status_path, {"k6_status": process.returncode, "points_sha256": digest})
        if (process.returncode and not (recording and process.returncode == 99)) or any(row["failure"] for row in checks):
            if config["protocol"] == "gsr" or config.get("expected_file"):
                write(gaps_path, [{"request": r["id"], "reason": r["failure"]} for r in checks if r["failure"]])
            raise ValueError(f"{name}: semantic preflight/load failed; see retained log") from transfer_error
        if transfer_error is not None:
            raise transfer_error
        successful = True
        return output, checks
    finally:
        cleanup_generator(ssh, container, pending, successful)


def run_k6(ids, directory, config, name):
    config_file = directory / (name + "-input.json")
    output = directory / (name + ".jsonl")
    write(config_file, config)
    relative = directory.relative_to(ROOT / "results")
    entry_script = f"/tests/{k6_script_files(config.get('protocol', 'ogc'))[0]}"
    args = ["docker", "exec", ids["k6"], "k6", "run", "--quiet", "--log-format", "json",
            "--out", f"json=/results/{relative}/{output.name}",
            "--env", f"CAMPAIGN_INPUT=/results/{relative}/{config_file.name}",
            entry_script]
    with (directory / (name + ".log")).open("w") as log:
        process = subprocess.run(args, check=False, stdout=log, stderr=subprocess.STDOUT, timeout=config["duration"] + DRAIN_SECONDS + 180)
    checks = preflight_results((directory / (name + ".log")).read_text())
    write(directory / (name + "-preflight.json"), checks)
    expected_ids = {r["id"] for r in config["requests"] + config.get("preflight_requests", [])}
    observed_ids = [row["id"] for row in checks]
    if set(observed_ids) != expected_ids or len(observed_ids) != len(expected_ids):
        raise ValueError(f"{name}: incomplete or duplicated semantic preflight receipt")
    if process.returncode or any(row["failure"] for row in checks):
        if config["protocol"] == "gsr" or config.get("expected_file"):
            write(directory / "coverage-gaps.json", [{"request": r["id"], "reason": r["failure"]}
                  for r in checks if r["failure"]])
        raise ValueError(f"{name}: semantic preflight/load failed; see retained log")
    return output, checks


def wait_ready(compose, server, log, corpus_key="v1", *, reuse=False):
    seconds = 1800 if corpus_key == "v2" else 300
    env = os.environ.copy()
    env.pop("GEOBENCH_AUDIT_CHAIN_KEY", None)
    options = []
    if server == "honua":
        if reuse:
            # A diagnostic fixture keeps its existing container and keyed audit rows.
            options.append("--no-recreate")
        else:
            env["GEOBENCH_AUDIT_CHAIN_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    subprocess.run([*compose, "up", "-d", *options, "--wait", "--wait-timeout", str(seconds)], check=True, env=env,
                   stdout=log, stderr=subprocess.STDOUT, timeout=seconds + 60)


def prepare_statistics(db, tables, corpus, protocol, path):
    """Complete complex OGC bulk-load maintenance before collecting any measurements."""
    if (corpus, protocol) != ("v2", "ogc"):
        for table in tables:
            command("docker", "exec", db, "psql", "-U", "geobench", "-d", "geobench", "-c", f"ANALYZE public.{table}")
        return
    if not tables or not all(re.fullmatch("[a-z_][a-z0-9_]*", name) for name in tables):
        raise ValueError("Invalid complex fixture tables")
    targets = ", ".join("public." + table for table in tables)
    statement = f"VACUUM (ANALYZE) {targets}"
    receipt = {"statement": statement, "workers": [], "ready": False}
    psql = ["psql", "-X", "-U", "geobench", "-d", "geobench", "-At", "-v", "ON_ERROR_STOP=1", "-c"]
    maintenance = ["docker", "exec", "-e", "PGOPTIONS=-c statement_timeout=600000", db, *psql]
    try:
        # Both servers sort by ID within category. Check the exact definition,
        # including on diagnostic attempts that reuse an existing fixture.
        if "bench_parcels" in tables:
            index = "CREATE INDEX idx_bench_parcels_category_id ON public.bench_parcels USING btree (category, id)"
            command(*maintenance, index.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS "), timeout=610)
            receipt["index"] = command("docker", "exec", db, *psql,
                                       "SELECT pg_get_indexdef(indexrelid) FROM pg_index "
                                       "WHERE indexrelid = 'public.idx_bench_parcels_category_id'::regclass "
                                       "AND indisvalid AND indisready AND indislive", timeout=10)
            if receipt["index"] != index:
                raise ValueError("Invalid complex OGC parcel index")
        started = time.monotonic()
        command(*maintenance, statement, timeout=610)
        after_vacuum = time.monotonic()
        receipt["vacuum_seconds"] = after_vacuum - started
        # Workers may still be processing other relations from the same import.
        # Do not change autovacuum settings for any part of the campaign.
        while time.monotonic() - after_vacuum < 300:
            workers = int(command("docker", "exec", db, *psql,
                                  "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                  "AND backend_type = 'autovacuum worker'", timeout=10))
            receipt["workers"].append(workers)
            receipt["wait_seconds"] = time.monotonic() - after_vacuum
            if receipt["workers"][-3:] == [0, 0, 0] and receipt["wait_seconds"] <= 300:
                receipt["ready"] = True
                return
            time.sleep(1)
        raise ValueError("Post-load autovacuum did not finish within five minutes")
    finally:
        write(path / "post-load.json", receipt)


def provisioning_host(control_host, sut_bind_ip="127.0.0.1"):
    """Return the reachable host address for SUT adapter setup and REST checks."""
    if sut_bind_ip in ("0.0.0.0", "::", "127.0.0.1"):
        return control_host
    return f"[{sut_bind_ip}]" if ":" in sut_bind_ip else sut_bind_ip


def isolated_allowed_hosts(isolated):
    if not isolated:
        return None
    hosts = [isolated["sut_host"]]
    bind_ip = isolated.get("sut_bind_ip", "0.0.0.0")
    if bind_ip not in ("0.0.0.0", "::", "127.0.0.1") and bind_ip not in hosts:
        hosts.append(bind_ip)
    return hosts


def validate_database(database, corpus_key):
    actual = (database.get("settings") or {}).get("track_activity_query_size")
    if actual != str(TRACK_ACTIVITY_QUERY_BYTES):
        raise ValueError(f"Expected track_activity_query_size={TRACK_ACTIVITY_QUERY_BYTES} bytes, got {actual!r}")
    if corpus_key == "v2":
        if database["rows"] <= 0 or not database["analyzed"]:
            raise ValueError("Complex corpus tables must contain analyzed rows")
    elif database["rows"] != 100000 or not database["analyzed"]:
        raise ValueError("Dataset must contain 100K analyzed points")


def gate_comparison(directory, manifest):
    """Require replayed controls before collecting a comparison with rotation."""
    if balanced_calibration(manifest) or record_invalid_windows(manifest):
        from paired_features import verify_calibrations
        verify_calibrations(directory, manifest)


def execute_windows(path, manifest, attempt, config, execute_k6, observer, timed_sample_rate, save):
    recording = record_invalid_windows(manifest)
    if recording:
        config["record_invalid_windows"] = True
    for scenario in manifest["scenarios"]:
        parts = scenario.split(":")
        config.update({"scenario": parts[0], "vus": int(parts[2]) if len(parts) == 3 and parts[1] == "vus" else 10,
                       "rate": int(parts[2]) if len(parts) == 3 and parts[1] == "rate" else None,
                       "validation_sample_rate": timed_sample_rate})
        print(f"{attempt['id']} {scenario}: warmup, measurement, drain", flush=True)
        observer.activity = scenario + ":warmup-and-drain"
        config.update({"phase": "warmup", "duration": manifest["warmup"]})
        warm_path, _ = execute_k6(config, scenario + "-warmup")
        warm = (summarize_window(path, manifest, attempt["response_contract"], scenario, "warmup")
                if recording else summarize_phase(warm_path, manifest, scenario, "warmup"))
        if warm["failures"] and not recording:
            raise ValueError(f"Warmup failed: {warm['failures']}")
        observer.activity = scenario + ":measurement-and-drain"
        config.update({"phase": "measurement", "duration": manifest["measurement"]})
        offset = mixed_validation_offset(manifest, scenario, "measurement", attempt.get("repetition"))
        measured = config if offset is None else dict(config, mixed_validation_offset=offset)
        measured_path, _ = execute_k6(measured, scenario + "-measurement")
        row = (summarize_window(path, manifest, attempt["response_contract"], scenario, "measurement",
                                repetition=attempt.get("repetition"))
               if recording else summarize_phase(measured_path, manifest, scenario, "measurement"))
        row.update({"warmup": warm, "offered_rate": config["rate"], "offered_iterations": config["rate"] * manifest["measurement"] if config["rate"] else None, "vus": config["vus"]})
        required = set(manifest["corpus"]["mixed"]) if parts[0] == "mixed" else {parts[0]}
        excess = over_budget(row)
        if excess:
            print(f"{attempt['id']} {scenario}: failed, {excess}", flush=True)
        if not recording and not excess and not required <= set(row["requests"]):
            row["failures"].append("missing measured corpus requests")
        attempt["rows"][scenario] = row
        save()
        if row["failures"] and not recording:
            raise ValueError(f"Measured scenario failed: {row['failures']}")


def execute_attempt(directory, manifest, attempt, save, calibration_workload=None):
    verify_snapshot(directory, manifest)
    generator_cpus = manifest.get("generator_budget", generator_budget())["cpus"]
    server = attempt["server"]
    if server == "honua" and manifest.get("managed_kms") and kms_binding(os.environ) != manifest["managed_kms"]:
        raise ValueError("Managed KMS selectors differ from the prepared campaign")
    fixture = manifest.setdefault("fixtures", {}).get(server) if manifest.get("reuse_fixture") else None
    owner = manifest["owner"] + ("-fixture-" + server if manifest.get("reuse_fixture") else "-" + attempt["id"])
    if fixture and (fixture["binding"] != manifest["binding"] or record_resources(owner) != fixture["resources"]):
        raise ValueError("Owned fixture identity or fingerprint has changed")
    path = directory / attempt["id"]
    path.mkdir()
    compose_file = path / "compose.json"
    isolated = manifest.get("isolated_generator")
    sut_bind_ip = isolated["sut_bind_ip"] if isolated else "127.0.0.1"
    extra_allowed_host = isolated_allowed_hosts(isolated)
    corpus_key = manifest.get("corpus_key", "v1")
    active_tables = sorted(manifest["corpus"].get("tables", {}).keys()) or [manifest["corpus"].get("table", "bench_points")]
    db_sql = db_fingerprint_sql(active_tables) if corpus_key == "v2" else DB_FINGERPRINT_SQL
    composition = make_compose(owner, server, manifest["images"], manifest.get("honua_profile", "baseline"),
                               generator_cpus, manifest.get("control_host", "localhost"),
                               sut_bind_ip=sut_bind_ip, extra_allowed_host=extra_allowed_host,
                               number_matched_policy=manifest.get("number_matched_policy", "Exact"),
                               corpus_key=corpus_key, protocol=manifest["protocol"], test_kms=manifest.get("test_kms"),
                               managed_kms=manifest.get("managed_kms"), v2_ogc_work_mem_mib=manifest.get("v2_ogc_work_mem_mib"))
    for volume in composition["services"]["k6"]["volumes"]:
        if volume.get("target") == "/tests":
            volume["source"] = str(directory / "harness" / "src/tests")
    write(compose_file, composition)
    compose = ["docker", "compose", "-p", owner, "-f", str(compose_file)]
    identities = {}
    ids = {}
    gsr_logging_pending = False
    attempt.update({"status": "running", "owner": owner, "rows": {}, "fairness_failures": []})
    save()
    try:
        with (path / "provision.log").open("w") as log:
            try:
                wait_ready(compose, server, log, corpus_key, reuse=bool(fixture))
            finally:
                identities = record_resources(owner)
                attempt["resources"] = identities
                save()
            ids = {name: command(*compose, "ps", "-q", name) for name in (server, "postgis-" + server, "k6")}
            runtime = runtime_receipt(ids, manifest["images"], manifest.get("honua_profile", "baseline"), generator_cpus, manifest.get("managed_kms"))
            write(path / "runtime.json", runtime)
            for service, spec in manifest["effective_compose"][server]["services"].items():
                if runtime[service].get("cpuset") != (spec.get("cpuset") or None):
                    raise ValueError(f"Runtime CPU placement drift: {service}")
            if runtime["docker_engine"] != manifest["host_identity"]["docker_engine"]:
                raise ValueError("Docker engine identity/resource drift from prepared campaign")
            if server == "geoserver":
                jars = runtime_jars(ids[server], manifest["images"][server]["reference"])
                versions = validate_plugin_jars(jars, manifest["protocol"] == "gsr")
                write(path / "plugins.json", {"versions": versions, "sha256": sorted(jars),
                      "java": command("docker", "exec", ids[server], "java", "-version", stderr=subprocess.STDOUT)})
            if fixture and (runtime != fixture["runtime"] or fingerprint(sql(ids["postgis-" + server], db_sql)) != fixture["database_fingerprint"]):
                raise ValueError("Reused fixture runtime/database fingerprint changed")
            port = inspect(ids[server])["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"]
            base = f"http://{provisioning_host(manifest.get('control_host', 'localhost'), sut_bind_ip)}:{port}"
            env = {**os.environ, "COMPOSE_PROJECT_NAME": owner, "COMPOSE_FILE": str(compose_file),
                   "HONUA_URL": base, "GS_URL": base, "HONUA_STORAGE_PROFILE": "source",
                   "HONUA_API_KEY": composition["services"][server]["environment"].get("HONUA_ADMIN_PASSWORD", "GeoBench-Admin-Key-2026!"),
                   "GS_PASS": composition["services"][server]["environment"].get("GEOSERVER_ADMIN_PASSWORD", "geoserver"),
                   "HONUA_RESTART_ON_VERIFY_FAIL": "0", "GEOBENCH_TESTS": "attribute-filter",
                   "GEOBENCH_CORPUS": corpus_key,
                   "GEOSERVER_MAX_CONNECTIONS": "6", "GEOSERVER_MIN_CONNECTIONS": "3",
                   "GEOSERVER_PREPARED_STATEMENTS": "true",
                   "GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS": str(GEOSERVER_MAX_OPEN_PREPARED_STATEMENTS)}
            if not fixture:
                # Publication snapshots and live extents for the million-row
                # complex fixture are separate from the PostGIS bootstrap.
                setup_timeout = 2400 if corpus_key == "v2" else 180
                subprocess.run(["bash", str(directory / "harness" / "adapters" / server / "setup.sh")], env=env, cwd=ROOT,
                               stdout=log, stderr=subprocess.STDOUT, check=True, timeout=setup_timeout)
        if server == "geoserver":
            write(path / "geoserver-logging-before.json", geoserver_logging(base, env["GS_PASS"]))
            gsr_logging_pending = manifest["protocol"] == "gsr"
        store = geoserver_store(base, env["GS_PASS"]) if server == "geoserver" else None
        service = None
        if store:
            write(path / "effective-store.json", store)
            if manifest["protocol"] == "ogc":
                service = geoserver_sorting(base, env["GS_PASS"], configure=not fixture)
                write(path / "effective-service.json", service)
        db = ids["postgis-" + server]
        if server == "honua" and manifest.get("managed_kms"):
            receipt = sql(db, managed_source_sql(active_tables))
            require_managed_source(receipt)
            write(path / "managed-source.json", receipt)
        prepare_statistics(db, active_tables, corpus_key, manifest["protocol"], path)
        database = sql(db, db_sql)
        write(path / "database.json", database)
        validate_database(database, corpus_key)
        validate_ogc_work_mem(manifest, database)
        attempt["database_fingerprint"] = fingerprint(database)
        traffic_base = f"http://{isolated['sut_host']}:{port}" if isolated else f"http://{server}:8080"
        if manifest["protocol"] == "wms":
            expected = {
                **manifest["corpus"],
                "requests": [
                    {**req, "width": int(req.get("width", manifest["corpus"].get("width", 256))),
                     "height": int(req.get("height", manifest["corpus"].get("height", 256))),
                     "url": request_url(server, "wms", req, traffic_base, corpus=manifest["corpus"])}
                    for req in manifest["corpus"]["requests"]
                ],
                "preflight_requests": [],
            }
        else:
            expected = oracle(manifest["corpus"], lambda statement: sql(db, statement))
            # Ascending IDs can coincide with natural database order even when sortby
            # is ignored. This reverse-order probe is preflight-only for both servers.
            probe_corpus = {**manifest["corpus"], "requests": [{"id": "ordering-desc", "order": "desc"}]}
            expected["preflight_requests"] = oracle(probe_corpus, lambda statement: sql(db, statement))["requests"]
            for request in expected["requests"] + expected["preflight_requests"]:
                request["url"] = request_url(server, manifest["protocol"], request, traffic_base, expected["limit"], corpus=manifest["corpus"])
        write(path / "oracle.json", expected)
        if corpus_key == "v2":
            share_expected_values(path, expected)
        timed_sample_rate = manifest.get("validation_sample_rate", DEFAULT_VALIDATION_SAMPLE_RATE)
        load_budget = manifest.get("generator_budget", generator_budget(generator_cpus))
        tests_dir = directory / "harness" / "src/tests"

        def execute_k6(run_config, run_name):
            if isolated:
                return run_remote_k6(isolated, manifest["images"]["k6"]["reference"], load_budget, tests_dir, path, run_config, run_name)
            return run_k6(ids, path, run_config, run_name)

        first_scenario = manifest["corpus"]["requests"][0]["id"]
        config = {**expected, "protocol": manifest["protocol"], "duration": 1, "drain": DRAIN_SECONDS,
                  "phase": "warmup", "scenario": first_scenario, "vus": 1, "validation_sample_rate": 1,
                  "compression": manifest.get("compression", "identity"),
                  "require_exact_count": requires_exact_count(manifest)}
        if manifest.get("capture_gsr_page"):
            capture_gsr_page(path, config)
        # Separate SQL diagnostic pass: inspect actual reads, then disable tracing before warmup.
        profile = manifest.get("honua_profile", "baseline") if server == "honua" else None
        options = source_trace_options(manifest)
        with traced_statements(command, db, path / "source-query.log",
                               {"log_min_duration_statement": 0, "auto_explain.log_min_duration": 0},
                               {"log_min_duration_statement": -1, "auto_explain.log_min_duration": -1}):
            if profile in CACHE_ASSISTED_PROFILES:
                # Binds each stored total in the log to its table.
                for statement in record_source_oids(sorted(options["allowed_tables"])):
                    psql(command, db, statement)
            _, checks = execute_k6(config, "preflight")
        trace = (path / "source-query.log").read_text()
        write(path / "source-query.json", validate_source_trace(trace, profile, **options))
        attempt["response_contract"] = response_contract(manifest["protocol"], checks)
        # Pressure probe is diagnostic traffic before any timed comparison.
        config.update({"duration": 6, "vus": 10, "phase": "warmup", "validation_sample_rate": timed_sample_rate})
        with Observer(path, list(ids.values()), db) as pressure_observer:
            probe = {**config, "renderer_passes": 256} if manifest["protocol"] == "wms" else config
            execute_k6(probe, "pressure-probe")
        pressure_receipt = pressure_observer.summary()
        write(path / "pressure-probe.json", pressure_receipt)
        pressure = pressure_receipt["max_database_pressure"]
        if pressure_receipt["failures"] or not pressure_receipt["samples"]:
            raise ValueError("Pressure diagnostic has missing observations")
        if pressure["source_sessions"] > BUDGET["source_connections"] or pressure["source_active"] > BUDGET["source_connections"]:
            raise ValueError("Fairness preflight: observed source-query pressure exceeds six connections")

        if calibration_workload is not None:
            # Separate calibration ledger: this never creates comparison measurement rows.
            summary = calibration_workload(path, ids, db, config, attempt, save)
        else:
            if manifest["mode"] == "comparison":
                reasons = calibration_failures(manifest.get("calibration"), manifest["binding"])
                if reasons:
                    raise ValueError("Comparison calibration prerequisite: " + "; ".join(reasons))
            with Observer(path, list(ids.values()), db) as observer:
                execute_windows(path, manifest, attempt, config, execute_k6, observer, timed_sample_rate, save)
            summary = observer.summary()
        write(path / "bottlenecks.json", summary)
        if summary["failures"] or not summary["samples"]:
            attempt["fairness_failures"].append("missing/failed five-second telemetry")
        pressure = summary["max_database_pressure"]
        if pressure["source_sessions"] > BUDGET["source_connections"] or pressure["source_active"] > BUDGET["source_connections"]:
            attempt["fairness_failures"].append("observed source-query pressure exceeds six connections")
        # Verify effective settings and image/resource identity again after traffic.
        if runtime_receipt(ids, manifest["images"], manifest.get("honua_profile", "baseline"), generator_cpus, manifest.get("managed_kms")) != runtime or fingerprint(sql(db, db_sql)) != attempt["database_fingerprint"]:
            attempt["fairness_failures"].append("runtime/database configuration drift")
        if server == "geoserver":
            gsr_logging_pending = False  # Never retry a failed readback.
            write(path / "geoserver-logging-after.json", geoserver_logging(base, env["GS_PASS"]))
            current_jars = runtime_jars(ids[server], manifest["images"][server]["reference"])
            if sorted(jars) != sorted(current_jars) or geoserver_store(base, env["GS_PASS"]) != store:
                attempt["fairness_failures"].append("GeoServer plugin or datastore configuration drift")
            if service is not None:
                current_service = geoserver_sorting(base, env["GS_PASS"])
                write(path / "effective-service-after.json", current_service)
                if current_service != service:
                    attempt["fairness_failures"].append("GeoServer feature service configuration drift")
        attempt["status"] = "passed" if not attempt["fairness_failures"] else "failed"
        if (calibration_workload is None and attempt["status"] == "passed" and record_invalid_windows(manifest)
                and any(r["failures"] or r["warmup"]["failures"] for r in attempt["rows"].values())):
            attempt["status"] = "invalid_measurements"
    except (OSError, ValueError, subprocess.SubprocessError, KeyError) as exc:
        attempt.update({"status": "failed", "error": str(exc)})
        if gsr_logging_pending:
            # A failed GSR preflight or oversized page can itself be diagnostic evidence.
            # Record the live profile before teardown without replacing the primary failure.
            try:
                write(path / "geoserver-logging-after.json", geoserver_logging(base, env["GS_PASS"]))
            except (OSError, ValueError) as check:
                attempt["fairness_failures"].append(f"GeoServer logging readback failed after GSR failure: {check}")
        if (path / "coverage-gaps.json").exists():
            attempt["coverage_gaps"] = json.loads((path / "coverage-gaps.json").read_text())
        print(f"{attempt['id']}: {exc}", flush=True)
    except KeyboardInterrupt:
        attempt.update({"status": "interrupted", "error": "interrupted; retained as failed evidence"})
        raise
    finally:
        retained = False
        try:
            for name, identity in ids.items():
                if name == "k6":
                    continue
                try:
                    capture_container_log(path / (name + "-container.log"), identity)
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    attempt.setdefault("container_log_errors", {})[name] = str(exc)
                    attempt.setdefault("error", f"Failed to retain {name} container log: {exc}")
                    if attempt["status"] != "interrupted":
                        attempt["status"] = "failed"
            # Recover IDs even when provisioning was interrupted. Never remove other projects.
            identities = record_resources(owner)
            attempt["resources"] = identities
            save()
            if manifest.get("reuse_fixture") and attempt["status"] == "passed":
                command("docker", "stop", *identities["container"])
                manifest["fixtures"][server] = {"owner": owner, "resources": identities, "runtime": runtime,
                    "binding": manifest["binding"], "database_fingerprint": attempt["database_fingerprint"]}
                write(directory / "campaign.json", manifest)
                retained = True
        finally:
            # Evidence capture can exhaust the disk, including the space needed by save().
            if not retained:
                cleanup(owner, identities)
                manifest.get("fixtures", {}).pop(server, None)
            attempt["cleaned"] = not retained
        attempt["artifact_sha256"] = tree_hashes(path, relative_to=directory)
        save()


def smoke_schedule(corpus, protocol, *, sample_rate=None, scenarios=()):
    # The short window can end before every complex GET in the mix has returned.
    if (corpus, protocol) == ("v2", "ogc"):
        schedule = {"repetitions": 1, "warmup": 60, "measurement": 60, "smoke": True}
        if sample_rate == 100 and any(s.startswith("mixed:vus:") for s in scenarios):
            schedule["diagnostic_mixed_evidence"] = True
        return schedule
    return {"repetitions": 1, "warmup": 2, "measurement": 3, "smoke": True}


def diagnostic_subset(corpus, scenarios):
    """Retain only selected requests, including all constituents of any mixed scenario."""
    selected = set(scenarios)
    include_mixed = any(key.startswith("mixed:") for key in scenarios)
    if include_mixed:
        selected.update(corpus["mixed"])
    requests = [r for r in corpus["requests"] if r["id"] in selected]
    return {**corpus, "requests": requests, "mixed": corpus["mixed"] if include_mixed else [],
            "table": requests[0]["table"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=MODES, default="diagnostic")
    parser.add_argument("--servers", nargs="+", choices=("honua", "geoserver"), default=["honua", "geoserver"])
    parser.add_argument("--protocol", choices=("ogc", "gsr", "wms"), default="ogc")
    parser.add_argument("--corpus", choices=("v1", "v2"), default="v1",
                        help="Feature corpus version: v1 (100K points) or v2 (complex polygons/lines/reprojection/predicates)")
    parser.add_argument("--v2-ogc-work-mem-mib", type=int, choices=(16,),
                        help="Set PostgreSQL work_mem in MiB for both OGC v2 databases")
    parser.add_argument("--limit", type=int,
                        help="Override default feature page size (e.g. 1000)")
    parser.add_argument("--compression", choices=COMPRESSION_POLICIES, default="identity",
                        help="HTTP transport compression policy (identity, gzip, br, gzip,br)")
    parser.add_argument("--number-matched-policy", choices=NUMBER_MATCHED_POLICIES, default="Exact",
                        help="Honua OGC numberMatched policy: Exact (cross-product parity) or OmitWhenExpensive (default viewport mode)")
    parser.add_argument("--honua-profile", choices=HONUA_PROFILES, default="baseline",
                        help="Separate explicit database-planner controls from automatic bounded planning")
    parser.add_argument("--generator-cpus", type=int, default=BUDGET["cpus"],
                        help="Positive integer k6 CPU budget, equal for both products; server/database budgets stay fixed")
    parser.add_argument("--validation-sample-rate", type=int, default=DEFAULT_VALIDATION_SAMPLE_RATE,
                        help="Run full JSON oracle validation on 1-in-N timed requests (preflight always validates 100%%)")
    parser.add_argument("--control-host", choices=CONTROL_HOSTS, default="localhost",
                        help="Host for provisioning HTTP only; Docker Desktop coordinators use host.docker.internal")
    parser.add_argument("--generator-host",
                        help="Optional SSH target (user@host) for an isolated same-VPC load-generator VM")
    parser.add_argument("--sut-host",
                        help="Private VPC IP or hostname the isolated generator VM uses to reach this SUT")
    parser.add_argument("--sut-bind-ip", default="0.0.0.0",
                        help="Interface IP to bind the ephemeral SUT port when --generator-host is set (default 0.0.0.0)")
    parser.add_argument("--ssh-key", help="Optional SSH private key path for --generator-host")
    parser.add_argument("--ssh-port", type=int, help="Optional SSH port for --generator-host")
    parser.add_argument("--aws-kms-instance-profile", action="store_true",
                        help="Use two production AWS KMS keys with the SUT EC2 instance profile")
    parser.add_argument("--test-kms-network", help="Private Docker network for a diagnostic Honua KMS emulator")
    parser.add_argument("--test-kms-env", type=Path, help="Local emulator environment from Honua start-test-kms.sh")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--prepare-only", action="store_true", help="Write immutable inputs and calibration binding without starting stacks")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--scenarios", help="Comma-separated corpus IDs or mixed:vus:N / mixed:rate:N")
    parser.add_argument("--capture-gsr-page", action="store_true",
                        help="Diagnostic v2 GSR smoke only. Save the first page before semantic validation.")
    parser.add_argument("--v2-diagnostic-subset", action="store_true",
                        help="Diagnostic only: preflight selected v2 scenarios and the ordering probe")
    parser.add_argument("--arrival-rates", action="store_true")
    parser.add_argument("--reuse-fixture", action="store_true", help="Diagnostic only: reuse owned fingerprint-verified fixtures between repetitions")
    parser.add_argument("--smoke", action="store_true", help="Diagnostic only: one repetition, 2s warmup and 3s measurement (60s each for v2 OGC)")
    parser.add_argument("--record-invalid-windows", action="store_true",
                        help="Retain fully drained failed windows for a complete isolated v2 OGC comparison")
    parser.add_argument("--rotate-v1-controls", action="store_true",
                        help="Rotate all three controls on each fixture for a complete isolated v1 OGC comparison")
    parser.add_argument("--calibration", type=Path)
    for key in ("honua", "geoserver", "postgis", "k6"):
        parser.add_argument("--" + key + "-image", default=os.environ.get(key.upper() + "_IMAGE", ""))
    args = parser.parse_args()
    if args.rotate_v1_controls and (args.protocol != "ogc" or args.corpus != "v1" or args.record_invalid_windows):
        parser.error("--rotate-v1-controls requires v1 OGC with strict window validation")
    if args.v2_ogc_work_mem_mib is not None and (args.protocol != "ogc" or args.corpus != "v2"):
        parser.error("--v2-ogc-work-mem-mib requires --protocol ogc --corpus v2")
    tuned_comparison = args.v2_ogc_work_mem_mib is not None and args.mode == "comparison"
    if tuned_comparison and not args.record_invalid_windows:
        parser.error("Balanced calibration for --v2-ogc-work-mem-mib comparisons requires --record-invalid-windows")
    try:
        load_budget = generator_budget(args.generator_cpus)
        sample_rate = validation_sample_rate(args.validation_sample_rate)
        if args.aws_kms_instance_profile and ("honua" not in args.servers or args.test_kms_network or args.test_kms_env):
            parser.error("AWS KMS instance-profile runs require Honua with no test emulator")
        managed_kms = kms_binding(os.environ) if args.aws_kms_instance_profile else None
        test_kms = read_test_kms(args.test_kms_network, args.test_kms_env)
        if test_kms and (args.mode != "diagnostic" or "honua" not in args.servers):
            parser.error("The test KMS requires a diagnostic campaign with Honua")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if bool(args.generator_host) != bool(args.sut_host):
        parser.error("--generator-host and --sut-host must be specified together")
    isolated_generator = None
    if args.generator_host:
        isolated_generator = {
            "generator_host": args.generator_host,
            "sut_host": args.sut_host,
            "sut_bind_ip": args.sut_bind_ip,
        }
        if args.ssh_key:
            isolated_generator["ssh_key"] = args.ssh_key
        if args.ssh_port:
            isolated_generator["ssh_port"] = args.ssh_port
    if len(set(args.servers)) != len(args.servers) or (args.mode == "comparison" and set(args.servers) != {"honua", "geoserver"}):
        parser.error("Comparison requires both servers; duplicate servers are invalid")
    if args.reuse_fixture and args.mode != "diagnostic":
        parser.error("Fixture reuse is diagnostic only")
    if args.smoke and args.mode != "diagnostic":
        parser.error("Smoke overrides are diagnostic only")
    if args.capture_gsr_page and (args.mode != "diagnostic" or not args.smoke or args.protocol != "gsr"
                                  or args.corpus != "v2" or args.compression != "identity"
                                  or args.limit is not None or args.v2_diagnostic_subset):
        parser.error("--capture-gsr-page requires an unmodified identity-encoded v2 GSR diagnostic smoke")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer")
    if args.number_matched_policy != "Exact" and args.mode == "comparison" and "geoserver" in args.servers:
        parser.error("Comparison with GeoServer requires --number-matched-policy Exact for cross-product count parity")
    if args.honua_profile != "baseline" and "honua" not in args.servers:
        parser.error("A tuned Honua profile requires Honua in --servers")
    os.chdir(ROOT)
    corpus_key = "raster" if args.protocol == "wms" else args.corpus
    corpus = protocol_corpus(json.loads((ROOT / CORPORA[corpus_key]).read_text()), args.protocol)
    if args.limit is not None and args.protocol != "wms":
        corpus["limit"] = args.limit
    if args.compression != "identity":
        corpus["compression"] = args.compression
    scenarios = args.scenarios.split(",") if args.scenarios else [r["id"] for r in corpus["requests"]] + [f"mixed:vus:{v}" for v in CONCURRENCY]
    if args.arrival_rates:
        scenarios += [f"mixed:rate:{rate}" for rate in ARRIVAL_RATES]
    valid = {r["id"] for r in corpus["requests"]} | {f"mixed:vus:{v}" for v in CONCURRENCY} | {f"mixed:rate:{v}" for v in ARRIVAL_RATES}
    if not scenarios or len(set(scenarios)) != len(scenarios) or not set(scenarios) <= valid:
        parser.error("Unknown or duplicate scenarios")
    if args.v2_diagnostic_subset:
        if corpus_key != "v2" or args.mode != "diagnostic" or not args.scenarios:
            parser.error("--v2-diagnostic-subset requires --mode diagnostic --corpus v2 and --scenarios")
        corpus = diagnostic_subset(corpus, scenarios)
    images = resolve_images(args)
    small_dataset = ROOT / "data/small/init.sql"
    if not small_dataset.exists():
        subprocess.run([sys.executable, "data/small/generate.py"], check=True)
    dataset_hashes = {"data/small/init.sql": hashlib.sha256(small_dataset.read_bytes()).hexdigest()}
    if corpus_key == "v2":
        complex_dataset = ROOT / "data/complex/init.sql"
        if not complex_dataset.exists():
            subprocess.run([sys.executable, "data/complex/generate.py"], check=True)
        with complex_dataset.open("rb") as stream:
            dataset_hashes["data/complex/init.sql"] = hashlib.file_digest(stream, "sha256").hexdigest()
        dataset_sha256 = fingerprint(dataset_hashes)
    else:
        dataset_sha256 = dataset_hashes["data/small/init.sql"]
    sut_bind_ip = isolated_generator["sut_bind_ip"] if isolated_generator else "127.0.0.1"
    extra_allowed_host = isolated_allowed_hosts(isolated_generator)
    profile_prefix = {"ogc": "stable-ogc", "gsr": "community-gsr", "wms": "oracle-wms"}[args.protocol]
    manifest = {"schema": 1, "mode": args.mode, "protocol": args.protocol,
                "corpus_key": corpus_key,
                "compression": args.compression,
                "number_matched_policy": args.number_matched_policy,
                "reuse_fixture": args.reuse_fixture, "control_host": args.control_host,
                "honua_profile": args.honua_profile,
                "validation_sample_rate": sample_rate,
                "profile": profile_prefix + "-source-bounded",
                **MODES[args.mode], "scenarios": scenarios, "servers": args.servers,
                "budget": BUDGET, "generator_budget": load_budget,
                BUDGET_KEY: MAX_EXPLICIT_ERROR_RATE,
                "seed": args.seed, "images": images, "corpus": corpus,
                "host_identity": host_identity(),
                "harness": {"commit": command("git", "rev-parse", "HEAD"), "content": source_fingerprint(),
                            "dirty": bool(command("git", "status", "--porcelain", "--untracked-files=no"))},
                "dataset_sha256": dataset_sha256,
                "honua_compilation": images.get("honua", {}).get("labels", {}).get("honua.runtime.compilation", "unverified-diagnostic"),
                "effective_compose": {s: make_compose(
                    "fingerprint", s, images, args.honua_profile, args.generator_cpus, args.control_host,
                    sut_bind_ip=sut_bind_ip, extra_allowed_host=extra_allowed_host,
                    number_matched_policy=args.number_matched_policy, corpus_key=corpus_key, protocol=args.protocol,
                    test_kms=test_kms, managed_kms=managed_kms, v2_ogc_work_mem_mib=args.v2_ogc_work_mem_mib)
                    for s in args.servers}}
    if managed_kms:
        manifest["managed_kms"] = managed_kms
    if test_kms:
        manifest["test_kms"] = test_kms
    if isolated_generator:
        manifest["isolated_generator"] = isolated_generator
    if corpus_key == "v2":
        manifest["profile"] += "-corpus-v2"
    if args.v2_ogc_work_mem_mib is not None:
        manifest["v2_ogc_work_mem_mib"] = args.v2_ogc_work_mem_mib
        manifest["profile"] += f"-work-mem-{args.v2_ogc_work_mem_mib}mib"
    validate_ogc_work_mem(manifest)
    if args.capture_gsr_page:
        manifest["capture_gsr_page"] = True
    if args.v2_diagnostic_subset:
        manifest["profile"] += "-diagnostic-subset"
    if args.limit is not None:
        manifest["profile"] += f"-limit-{args.limit}"
    if args.compression != "identity":
        manifest["profile"] += f"-{args.compression.replace(',', '-')}"
    if args.number_matched_policy != "Exact":
        manifest["profile"] += "-omit-count"
    if args.honua_profile != "baseline":
        manifest["profile"] += "-honua-" + args.honua_profile
    if args.generator_cpus != BUDGET["cpus"]:
        manifest["profile"] += f"-generator-{args.generator_cpus}cpu"
    if sample_rate != DEFAULT_VALIDATION_SAMPLE_RATE:
        manifest["profile"] += f"-valsample-{sample_rate}"
    if "honua" in args.servers and manifest["honua_compilation"] != "native-aot":
        manifest["profile"] += "-honua-jit-or-unverified-diagnostic"
    if args.smoke:
        manifest.update(smoke_schedule(corpus_key, args.protocol, sample_rate=sample_rate, scenarios=scenarios))
    if args.record_invalid_windows:
        manifest["record_invalid_windows"] = True
        manifest["mixed_validation_design"] = MIXED_VALIDATION_DESIGN
    if args.record_invalid_windows or args.rotate_v1_controls:
        manifest["calibration_design"] = BALANCED_DESIGN
        balanced_calibration(manifest)
    manifest["binding"] = fingerprint(manifest)
    directory = (args.output or ROOT / "results" / ("features-" + time.strftime("%Y%m%dT%H%M%S"))).resolve()
    if not directory.is_relative_to(ROOT / "results"):
        parser.error("Output must be under results/ for the read-only input/output mount")
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        existing_manifest = directory / "campaign.json"
        if existing_manifest.exists():
            existing = json.loads(existing_manifest.read_text())
            if (not args.resume or existing["binding"] != manifest["binding"]
                    or existing.get("mixed_validation_design") != manifest.get("mixed_validation_design")
                    or existing.get("v2_ogc_work_mem_mib") != args.v2_ogc_work_mem_mib):
                raise ValueError("Resume refused before writing artifacts: configuration/harness fingerprint differs, or --resume missing")
            validate_ogc_work_mem(existing)
            if (tuned_comparison or args.rotate_v1_controls) and not balanced_calibration(existing):
                raise ValueError("Resume refused: expected balanced calibration")
        if args.calibration:
            calibration = json.loads(args.calibration.read_text())
            archive = directory / "calibration"
            archive.mkdir(exist_ok=True)
            for key in ("observer_off", "observer_on", "isolated_generator"):
                for index, row in enumerate(calibration.get(key, [])):
                    source = args.calibration.resolve().parent / row["raw_points"]
                    digest = hashlib.sha256(source.read_bytes()).hexdigest()
                    if digest != row["sha256"]:
                        raise ValueError("Calibration source artifact hash mismatch")
                    target = archive / f"{key}-{index}-{digest}.jsonl"
                    if target.exists() and target.read_bytes() != source.read_bytes():
                        raise ValueError("Calibration archive cannot overwrite different evidence")
                    if not target.exists():
                        shutil.copyfile(source, target)
                    row["raw_points"] = str(target)
            manifest["calibration"] = calibration
        manifest_file = directory / "campaign.json"
        attempts_file = directory / "attempts.json"
        if manifest_file.exists():
            previous = json.loads(manifest_file.read_text())
            if (not args.resume or previous["binding"] != manifest["binding"]
                    or previous.get("mixed_validation_design") != manifest.get("mixed_validation_design")):
                raise ValueError("Resume refused: workload/image/dataset/configuration/harness fingerprint differs, or --resume missing")
            if args.calibration:
                previous["calibration"] = manifest["calibration"]
                write(manifest_file, previous)
            manifest = previous
            attempts = json.loads(attempts_file.read_text())
            for attempt in attempts:
                if attempt["status"] in {"running", "scheduled"}:
                    attempt.update({"status": "interrupted", "error": "interrupted attempt retained; new campaign required for publication"})
                if not attempt.get("cleaned") and attempt.get("owner"):
                    cleanup(attempt["owner"], record_resources(attempt["owner"]))
                    attempt["cleaned"] = True
            manifest["fixtures"] = {}
        else:
            manifest["owner"] = "gb-" + uuid.uuid4().hex[:12]
            manifest["host"] = {"platform": platform.platform(), "cpu_count": os.cpu_count(), "load": os.getloadavg(),
                                "cpuinfo": Path('/proc/cpuinfo').read_text(), "memory": Path('/proc/meminfo').read_text()}
            first = random.Random(args.seed).randrange(len(args.servers))
            manifest["order"] = [manifest["servers"][(first + i) % len(args.servers):] + manifest["servers"][:(first + i) % len(args.servers)]
                                 for i in range(manifest["repetitions"])]
            attempts = []
            for folder in ("src/tests", "adapters", "scripts", "config"):
                shutil.copytree(ROOT / folder, directory / "harness" / folder, ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(ROOT / "docker-compose.yml", directory / "harness" / "docker-compose.yml")
            manifest["snapshot_sha256"] = tree_hashes(directory / "harness")
            write(manifest_file, manifest)
        verify_snapshot(directory, manifest)
        def save():
            write(attempts_file, attempts)
        save()
        if args.prepare_only:
            print(f"Prepared {directory}; calibration binding: {manifest['binding']}")
            return 0
        gate_comparison(directory, manifest)
        try:
            for rep, order in enumerate(manifest["order"], 1):
                for server in order:
                    if any(a["repetition"] == rep and a["server"] == server for a in attempts):
                        continue  # Never silently replace a failed attempt.
                    attempt = {"id": f"pair{rep}-{server}", "server": server, "repetition": rep, "status": "scheduled"}
                    attempts.append(attempt)
                    save()
                    execute_attempt(directory, manifest, attempt, save)
                if args.mode == "comparison" and any(a["repetition"] == rep and not completed_attempt(a, manifest) for a in attempts):
                    # Avoid hours of load after a reproducibility/correctness prerequisite fails.
                    for pending_rep in range(rep + 1, manifest["repetitions"] + 1):
                        for pending_server in manifest["order"][pending_rep - 1]:
                            if not any(a["repetition"] == pending_rep and a["server"] == pending_server for a in attempts):
                                attempts.append({"id": f"pair{pending_rep}-{pending_server}", "repetition": pending_rep,
                                                 "server": pending_server, "status": "not-run", "rows": {},
                                                 "error": "earlier pair failed prerequisites; scheduled repetition remains missing"})
                    save()
                    break
        finally:
            for fixture in manifest.get("fixtures", {}).values():
                cleanup(fixture["owner"], fixture["resources"])
                for attempt in attempts:
                    if attempt.get("owner") == fixture["owner"]:
                        attempt["cleaned"] = True
            manifest["fixtures"] = {}
            write(manifest_file, manifest)
            save()
            result = report(directory, manifest, attempts)
            print(f"Evidence: {directory}/report.md; valid={result['valid']}, publishable={result['publishable']}", flush=True)
        return 0 if (result["publishable"] if args.mode == "comparison" else result["valid"]) else 1


if __name__ == "__main__":
    def interrupt(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupt)
    with contextlib.suppress(BrokenPipeError), open(HOST_MEASUREMENT_LOCK, "a") as host_lock:
        try:
            fcntl.flock(host_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another feature campaign owns this host's measurement lock")
        sys.exit(main())
