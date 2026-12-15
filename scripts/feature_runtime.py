"""Owned Docker resources and lightweight five-second observations."""
import json
import math
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

from feature_contract import SOURCE_TABLES

LABEL = "io.geobench.campaign"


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
        deadline = time.monotonic()
        with self.path.open("a") as output:
            while not self.stop_event.is_set():
                start = time.monotonic()
                try:
                    pressure = sql(self.database, PRESSURE_SQL)
                    stats = command("docker", "stats", "--no-stream", "--format", "{{json .}}", *self.containers)
                    row = {"time": time.time(), "monotonic_seconds": time.monotonic(), "activity": self.activity, "database": pressure,
                           "containers": [json.loads(line) for line in stats.splitlines()],
                           "host": engine_host_sample(self.database),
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
