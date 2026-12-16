"""Owned Docker resources and lightweight five-second observations."""
import json
import math
import os
import re
import select
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from feature_contract import SOURCE_TABLES

LABEL = "io.geobench.campaign"


def validate_ogc_work_mem(manifest, database=None):
    """Check the declared profile against Compose and, when supplied, live pg_settings."""
    tuned = "v2_ogc_work_mem_mib" in manifest
    if not tuned and (manifest.get("protocol"), manifest.get("corpus_key")) != ("ogc", "v2"):
        return
    if tuned:
        mib = manifest["v2_ogc_work_mem_mib"]
        if (type(mib) is not int or mib != 16 or manifest.get("protocol") != "ogc"
                or manifest.get("corpus_key") != "v2"):
            raise ValueError("Only OGC v2 supports the 16 MiB work_mem profile")
    compose = manifest.get("effective_compose")
    servers = manifest.get("servers")
    if (not isinstance(compose, dict) or not compose or not isinstance(servers, list)
            or not all(isinstance(server, str) for server in servers)
            or set(compose) != set(servers) or len(compose) != len(servers)):
        raise ValueError("Missing work_mem database configuration")
    for server, config in compose.items():
        try:
            command = config["services"][f"postgis-{server}"]["command"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Missing PostgreSQL work_mem command for {server}") from exc
        if (not isinstance(command, list) or command[:1] != ["postgres"]
                or not all(isinstance(arg, str) for arg in command)):
            raise ValueError(f"Malformed PostgreSQL work_mem command for {server}")
        settings = [arg for arg in command if re.search(r"(?<!\w)(?:-c)?work_mem\b", arg, re.IGNORECASE)]
        if settings != (["work_mem=16MB"] if tuned else []) or (tuned and command[-2:] != ["-c", "work_mem=16MB"]):
            raise ValueError(f"Unexpected PostgreSQL work_mem command for {server}")
    if database is not None:
        if not isinstance(database, dict):
            raise ValueError("Invalid PostgreSQL work_mem evidence")
        settings = database.get("settings")
        if not isinstance(settings, dict) or settings.get("work_mem") != ("16384" if tuned else "4096"):
            raise ValueError("PostgreSQL work_mem differs from the campaign profile")


def command(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def inspect(container):
    return json.loads(command("docker", "inspect", container))[0]


def read_process_file(container, path, helper_image):
    """Read a /proc file of a container's main process, including shell-less images.

    Images without `cat` are read from a throwaway helper container that joins the
    target's PID namespace as the same user, so no extra privilege is needed.
    """
    try:
        return command("docker", "exec", container, "cat", path, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError as error:
        if error.returncode not in (126, 127) or not helper_image:
            raise
    user = inspect(container)["Config"].get("User") or "0"
    return command("docker", "run", "--rm", "--network", "none", "--pid", f"container:{container}",
                   "--user", user, "--entrypoint", "cat", helper_image, path)


def owned_ids(owner, kind="container"):
    return sorted(command("docker", kind, "ls", "-q", *(["-a"] if kind == "container" else []), "--filter", f"label={LABEL}={owner}").split())


def cleanup(owner, identities):
    """Delete only exact IDs recorded by this campaign, after checking ownership."""
    for kind in ("container", "volume", "network"):
        for identity in identities.get(kind, []):
            try:
                info = json.loads(command("docker", kind, "inspect", identity))[0]
            except subprocess.CalledProcessError:
                continue  # Already removed, never substitute a name or project-wide match.
            labels = info.get("Config", {}).get("Labels", {}) if kind == "container" else info.get("Labels", {})
            if (labels or {}).get(LABEL) != owner:
                raise ValueError(f"Refusing cleanup of unowned {kind}: {identity}")
            args = ["docker", kind, "rm"] + (["-f"] if kind == "container" else [])
            command(*args, identity)


def sql(container, statement):
    output = command("docker", "exec", "-e", "PGAPPNAME=geobench-observer", container,
                     "psql", "-X", "-U", "geobench", "-d", "geobench", "-At", "-v", "ON_ERROR_STOP=1", "-c", statement)
    return json.loads(output) if output else None


def engine_host_sample(container):
    """Read the container host's kernel view through an owned container, without privileges."""
    raw = command("docker", "exec", container, "cat", "/proc/loadavg", "/proc/stat", "/proc/meminfo",
                  "/proc/sys/kernel/random/boot_id")
    return _kernel_sample(container, raw)


def _kernel_sample(container, raw):
    lines = raw.splitlines()
    try:
        load = [float(value) for value in lines[0].split()[:3]]
        cpu = next(line for line in lines if line.startswith("cpu "))
        memory_index = next(index for index, line in enumerate(lines) if line.startswith("MemTotal:"))
        boot_id = str(uuid.UUID(lines[-1]))
        if len(load) != 3 or any(not math.isfinite(value) or value < 0 for value in load):
            raise ValueError("invalid load averages")
        if len(cpu.split()) < 5 or any(int(value) < 0 for value in cpu.split()[1:]):
            raise ValueError("invalid CPU counters")
        if int(lines[memory_index].split()[1]) <= 0:
            raise ValueError("invalid memory total")
    except (IndexError, StopIteration, ValueError) as exc:
        raise ValueError("Missing or malformed Docker engine kernel sample") from exc
    return {"scope": "docker-engine-kernel", "via_container": container, "boot_id": boot_id,
            "load": load, "cpu": cpu, "memory": "\n".join(lines[memory_index:-1]) + "\n"}


DB_FINGERPRINT_SQL = """
SELECT json_build_object(
 'version',version(),'postgis',PostGIS_Full_Version(),
 'rows',(SELECT count(*) FROM public.bench_points),
 'content',(SELECT md5(string_agg(row_to_json(p)::text,'' ORDER BY id)) FROM public.bench_points p),
 'indexes',(SELECT json_agg(indexdef ORDER BY indexname) FROM pg_indexes WHERE schemaname='public' AND tablename='bench_points'),
 'settings',(SELECT json_object_agg(name,setting ORDER BY name) FROM pg_settings
  WHERE name IN ('max_connections','shared_buffers','work_mem','maintenance_work_mem','effective_cache_size',
                'max_parallel_workers','max_parallel_workers_per_gather','random_page_cost','jit','default_statistics_target',
                'track_activity_query_size')),
 'analyzed',(SELECT last_analyze IS NOT NULL FROM pg_stat_user_tables WHERE relname='bench_points'))
"""


def db_fingerprint_sql(tables=None):
    """Return DB fingerprint SQL for v1 (bench_points) or multi-table v2 complex corpus."""
    names = sorted(tables) if tables else ["bench_points"]
    if names == ["bench_points"]:
        return DB_FINGERPRINT_SQL
    if not set(names).issubset(SOURCE_TABLES):
        raise ValueError(f"Unsupported fingerprint tables: {names}")
    row_exprs = ", ".join(f"'{t}', (SELECT count(*) FROM public.{t})" for t in names)
    total_expr = " + ".join(f"(SELECT count(*) FROM public.{t})" for t in names)
    in_list = ", ".join(f"'{t}'" for t in names)
    return f"""
SELECT json_build_object(
 'version',version(),'postgis',PostGIS_Full_Version(),
 'rows',({total_expr}),
 'table_rows',json_build_object({row_exprs}),
 'indexes',(SELECT json_agg(indexdef ORDER BY tablename, indexname) FROM pg_indexes WHERE schemaname='public' AND tablename IN ({in_list})),
 'settings',(SELECT json_object_agg(name,setting ORDER BY name) FROM pg_settings
  WHERE name IN ('max_connections','shared_buffers','work_mem','maintenance_work_mem','effective_cache_size',
                'max_parallel_workers','max_parallel_workers_per_gather','random_page_cost','jit','default_statistics_target',
                'track_activity_query_size')),
 'analyzed',(SELECT bool_and(last_analyze IS NOT NULL) FROM pg_stat_user_tables WHERE relname IN ({in_list})))
"""


PRESSURE_SQL = rf"""
SELECT json_build_object(
 'sessions',count(*) FILTER (WHERE backend_type='client backend'),
 'active',count(*) FILTER (WHERE state='active'),
 'source_sessions',count(*) FILTER (WHERE is_source),
 'source_active',count(*) FILTER (WHERE is_source AND state='active'),
 'parallel_workers',count(*) FILTER (WHERE backend_type='parallel worker'),
 'background',count(*) FILTER (WHERE backend_type NOT IN ('client backend','parallel worker')),
 'applications',COALESCE(json_agg(json_build_object('application',application_name,'state',state,'backend_type',backend_type)), '[]'::json))
FROM (
 SELECT backend_type, state, application_name,
        backend_type='client backend' AND query ~* '\m({"|".join(SOURCE_TABLES)})\M' AS is_source
 FROM pg_stat_activity WHERE pid<>pg_backend_pid() AND application_name<>'geobench-observer'
) AS activity
"""


# For a controller on the engine host, avoid starting psql and cat in the
# database cgroup every five seconds. Keep the query, cadence and host fields.
def local_observer_placement():
    if os.environ.get("GEOBENCH_LOCAL_OBSERVER") != "1":
        return {}
    unit = os.environ.get("GEOBENCH_OBSERVER_UNIT", "geobench-ogc")
    if not re.fullmatch(r"geobench-[a-z0-9-]+", unit):
        raise ValueError("Invalid GeoBench systemd unit")
    groups = {name: Path(f"/sys/fs/cgroup/system.slice/{name}.service/cpuset.cpus.effective").read_text().strip()
              for name in ("docker", "containerd", unit)}
    if any(v != "0-3,8-11" for v in groups.values()) or set(os.sched_getaffinity(0)) != {0, 1, 2, 3, 8, 9, 10, 11}:
        raise ValueError("Observer CPU placement drift")
    return {"observer": {"mode": "persistent-psql-direct-proc", "service_cpus": groups}}


def local_kernel_sample(boot_id):
    raw = "".join(Path("/proc", name).read_text() for name in
                  ("loadavg", "stat", "meminfo", "sys/kernel/random/boot_id"))
    sample = _kernel_sample(None, raw)
    if sample["boot_id"] != boot_id:
        raise ValueError("Controller and Docker engine must share a kernel")
    sample["via"] = "controller-procfs-verified-boot-id"
    return sample


def read_pressure(proc):
    # -0 ends each record with NUL. JSON from psql can span several lines.
    proc.stdin.write((PRESSURE_SQL + ";\n").encode())
    proc.stdin.flush()
    deadline = time.monotonic() + 4
    buf = bytearray()
    while b"\0" not in buf:
        if not select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError("No database pressure response")
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk or len(buf) + len(chunk) > 1048576:
            raise ValueError("Missing or oversized pressure response")
        buf.extend(chunk)
    if buf[-1] or buf.count(0) != 1:
        raise ValueError("Expected one database pressure record")
    sample = json.loads(buf[:-1])
    if not isinstance(sample, dict) or not all(type(sample.get(k)) is int and sample[k] >= 0
                                              for k in ("source_sessions", "source_active", "parallel_workers")):
        raise ValueError("Malformed database pressure record")
    return sample


@contextmanager
def sampler(database):
    if not local_observer_placement():
        yield (lambda: sql(database, PRESSURE_SQL)), (lambda: engine_host_sample(database))
        return
    boot = engine_host_sample(database)["boot_id"]
    local_kernel_sample(boot)
    args = ["docker", "exec", "-i", "-e", "PGAPPNAME=geobench-observer", database,
            "psql", "-X", "-qAt", "-0", "-U", "geobench", "-d", "geobench", "-v", "ON_ERROR_STOP=1"]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as proc:
        try:
            yield (lambda: read_pressure(proc)), (lambda: local_kernel_sample(boot))
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, args)
    if engine_host_sample(database)["boot_id"] != boot:
        raise ValueError("Container host changed during telemetry")
    local_observer_placement()


class Observer:
    def __init__(self, directory, containers, database):
        self.path = Path(directory) / "telemetry.jsonl"
        self.containers = containers
        self.database = database
        # Inspect before any warmup/measurement starts, including calibration.
        # Docker CPU percentages use 100% per logical CPU, not per quota.
        self.container_cpu_limits = {}
        for container in containers:
            info = inspect(container)
            cpus = info["HostConfig"]["NanoCpus"] / 1e9
            if not math.isfinite(cpus) or cpus <= 0:
                raise ValueError(f"Missing bounded CPU limit: {container}")
            self.container_cpu_limits[info["Name"].lstrip("/")] = cpus
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.failures = []
        self.max_pressure = {"source_sessions": 0, "source_active": 0, "parallel_workers": 0}
        self.samples = 0
        self.container_peaks = {}
        self.activity = "pressure-diagnostic"

    def run(self):
        try:
            with sampler(self.database) as (pressure_sample, host_sample):
                self._collect(pressure_sample, host_sample)
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError, KeyError) as exc:
            self.failures.append(f"{type(exc).__name__} {exc}")

    def _collect(self, pressure_sample, host_sample):
        deadline = time.monotonic()
        with self.path.open("a") as output:
            while not self.stop_event.is_set():
                start = time.monotonic()
                try:
                    pressure = pressure_sample()
                    stats = command("docker", "stats", "--no-stream", "--format", "{{json .}}", *self.containers)
                    row = {"time": time.time(), "monotonic_seconds": time.monotonic(), "activity": self.activity, "database": pressure,
                           "containers": [json.loads(line) for line in stats.splitlines()],
                           "host": host_sample(),
                           "controller": {"scope": "controller-kernel", "load": os.getloadavg(),
                                          "memory": Path('/proc/meminfo').read_text(),
                                          "cpu": Path('/proc/stat').read_text().splitlines()[0]},
                           "observer_seconds": time.monotonic() - start}
                    for container in row["containers"]:
                        name = container.get("Name", container.get("ID", "unknown"))
                        if name not in self.container_cpu_limits:
                            raise ValueError(f"CPU budget missing for observed container: {name}")
                        peaks = self.container_peaks.setdefault(name, {"cpu_percent": 0, "memory_percent": 0})
                        peaks["cpu_percent"] = max(peaks["cpu_percent"], float(container["CPUPerc"].rstrip("%")))
                        peaks["memory_percent"] = max(peaks["memory_percent"], float(container["MemPerc"].rstrip("%")))
                    for key in self.max_pressure:
                        self.max_pressure[key] = max(self.max_pressure[key], pressure[key])
                    self.samples += 1
                except (OSError, ValueError, subprocess.SubprocessError, KeyError) as exc:
                    row = {"time": time.time(), "error": str(exc)}
                    self.failures.append(str(exc))
                    self.stop_event.set()
                output.write(json.dumps(row) + "\n")
                output.flush()
                deadline += 5
                self.stop_event.wait(max(0, deadline - time.monotonic()))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop_event.set()
        self.thread.join(timeout=45)
        if self.thread.is_alive():
            self.failures.append("observer did not drain")

    def summary(self):
        signals = [f"{name}: sampled CPU reached 90% of {self.container_cpu_limits[name]:g}-core budget"
                   for name, peak in self.container_peaks.items()
                   if peak["cpu_percent"] >= 90 * self.container_cpu_limits[name]]
        signals += [f"{name}: sampled memory reached 90% of limit" for name, peak in self.container_peaks.items() if peak["memory_percent"] >= 90]
        if self.max_pressure["source_active"] >= 6:
            signals.append("source-query budget reached or exceeded in samples")
        return {"samples": self.samples, "max_database_pressure": self.max_pressure,
                "container_peaks": self.container_peaks, "container_cpu_limits": self.container_cpu_limits,
                "signals": signals,
                "failures": self.failures,
                "interpretation": "Sampled pressure, not an exact session peak; SQL tracing runs separately. CPU, memory and throttling need correlation with raw five-second samples."}
