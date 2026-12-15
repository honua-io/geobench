"""Run the exact same closed-loop HTTP client on an independent Linux host."""

import base64
import hashlib
import inspect
import json
import shlex
import subprocess
from pathlib import Path

from generator_ssh import ssh_base_args


def worker(block):
    # This function and the HTTP client are sent over SSH. Only stdlib is
    # required on the generator, and no server credentials travel with them.
    import base64
    import hashlib
    import json
    import os
    import platform
    import resource
    import sys
    from pathlib import Path

    args = json.load(sys.stdin)
    cpus = args.pop("cpus")
    memory = args.pop("memory_bytes")
    allowed = sorted(os.sched_getaffinity(0))
    if cpus > len(allowed):
        raise ValueError("Insufficient CPUs on generator")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not boot or boot == args.pop("sut_boot"):
        raise ValueError("WMS replay requires an independent generator")
    os.sched_setaffinity(0, allowed[:cpus])
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    identity = {
        "boot_id": boot,
        "python": platform.python_version(),
        "python_sha256": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
        "machine": platform.machine(),
        "available": allowed,
        "affinity": sorted(os.sched_getaffinity(0)),
        "address_space_bytes": resource.getrlimit(resource.RLIMIT_AS)[0],
    }
    if identity["affinity"] != allowed[:cpus] or identity["address_space_bytes"] != memory:
        raise ValueError("Failed to enforce generator budget")
    rows = block(**args)
    # Return bodies after the entire block has finished. Validation runs
    # outside the measurement interval, on the same machine as the oracles.
    for row in rows:
        row["body"] = base64.b64encode(row["body"]).decode("ascii")
    json.dump({"identity": identity, "rows": rows}, sys.stdout)


def worker_source(replay):
    return "\n".join((
        "import http.client, threading",
        "from time import perf_counter_ns",
        "from concurrent.futures import ThreadPoolExecutor",
        "from urllib.parse import urlsplit",
        inspect.getsource(replay.get), inspect.getsource(replay.block),
        inspect.getsource(worker), "worker(block)",
    ))


class Generator:
    def __init__(self, config, replay):
        self.source = worker_source(replay)
        self.metadata = {**config, "worker_sha256": hashlib.sha256(self.source.encode()).hexdigest()}
        self.sut_boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.metadata["sut_boot_id"] = self.sut_boot
        if not self.sut_boot:
            raise ValueError("Cannot identify SUT")
        self.command = [
            *ssh_base_args({}), "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            config["generator_host"], shlex.join(["python3", "-I", "-c", self.source]),
        ]

    def block(self, base, route, clients, attempts, warm, **options):
        payload = {"base": base, "route": route, "clients": clients, "attempts": attempts,
                   "warm": warm, **options, "cpus": self.metadata["cpus"],
                   "memory_bytes": self.metadata["memory_bytes"], "sut_boot": self.sut_boot}
        result = json.loads(subprocess.check_output(self.command, input=json.dumps(payload).encode(),
                                                   timeout=120 + 21 * (warm + attempts // clients)))
        if self.metadata.setdefault("identity", result["identity"]) != result["identity"]:
            raise ValueError("Remote generator changed during replay")
        rows = result["rows"]
        expected = {("warm", w, n + 1) for w in range(clients) for n in range(warm)}
        expected.update(("measure", n % clients, n + 1) for n in range(attempts))
        actual = {(row["phase"], row["worker"], row["request"]) for row in rows}
        if len(rows) != len(expected) or actual != expected:
            raise ValueError("Remote generator did not return the complete request ledger")
        for row in rows:
            row["body"] = base64.b64decode(row["body"], validate=True)
            if len(row["body"]) != row["bytes"]:
                raise ValueError("Body truncated during transfer")
        return rows
