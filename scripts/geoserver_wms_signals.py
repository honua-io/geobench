"""Collect bounded, private signals after a failed GeoServer GetFeatureInfo run."""

import argparse
import json
import os
import re
import select
import subprocess
import time
from pathlib import Path

TAIL_LINES = 2_000_000
MAX_BYTES = 128 * 1024 * 1024
MAX_SECONDS = 25
READ_SIZE = 64 * 1024
# Only these static strings and their counts can enter the result. A single
# exception may span multiple frames or repeat across concurrent requests.
SIGNALS = (
    "ServiceException", "ConcurrentModificationException", "NullPointerException",
    "IndexOutOfBoundsException", "IllegalStateException", "IllegalArgumentException",
    "OutOfMemoryError", "Java heap space", "GC overhead limit exceeded",
    "PSQLException", "Timeout waiting for idle object", "SocketTimeoutException",
    "ClientAbortException", "org.geoserver.wms.featureinfo.", "org.geotools.map.MapContent",
    "org.geotools.renderer.lite.StreamingRenderer",
)

# Read the JVM arguments in the container. Never return arbitrary options or
# the environment to the host, even if a property has an unexpected value.
JVM_FLAGS = r"""
command -v tr >/dev/null || exit 1
for proc in /proc/[0-9]*; do
  [ "$(cat "$proc/comm" 2>/dev/null)" = java ] || continue
  [ -r "$proc/cmdline" ] || exit 1
  echo java
  tr '\000' '\n' < "$proc/cmdline" | while IFS= read -r arg; do
    case "$arg" in
      -Dorg.geoserver.wms.featureinfo.render.enabled=false) echo render_disabled ;;
      -Dorg.geoserver.wms.featureinfo.render.enabled=*) echo render_other ;;
      -Dorg.geoserver.wms.featureinfo.minBuffer=3) echo buffer_three ;;
      -Dorg.geoserver.wms.featureinfo.minBuffer=*) echo buffer_other ;;
    esac
  done
done
"""


def jvm_flags(container):
    try:
        tokens = subprocess.check_output(
            ["docker", "exec", container, "sh", "-c", JVM_FLAGS],
            stderr=subprocess.DEVNULL, timeout=4,
        ).splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    if tokens.count(b"java") != 1:
        return None
    return {
        "render_disabled": tokens.count(b"render_disabled"),
        "other_render_value": tokens.count(b"render_other"),
        "min_buffer_three": tokens.count(b"buffer_three"),
        "other_buffer_value": tokens.count(b"buffer_other"),
    }


def scan(command):
    """Stream Docker output, retaining partial counts even if a limit is hit."""
    counts = dict.fromkeys(SIGNALS, 0)
    overlap = max(map(len, SIGNALS)) - 1
    consumed = 0
    previous = b""
    deadline = time.monotonic() + MAX_SECONDS
    status = "time_limit"
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        try:
            while consumed < MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    break
                chunk = os.read(process.stdout.fileno(), min(READ_SIZE, MAX_BYTES - consumed))
                if not chunk:
                    status = "tail_read" if process.wait(timeout=1) == 0 else "docker_failed"
                    break
                consumed += len(chunk)
                block = previous + chunk
                for name in SIGNALS:
                    token = name.encode("ascii")
                    counts[name] += block.count(token) - previous.count(token)
                previous = block[-overlap:]
            else:
                status = "byte_limit"
        except subprocess.TimeoutExpired:
            pass
        finally:
            if process.poll() is None:
                process.kill()
    return {"tail_lines_requested": TAIL_LINES, "bytes_read": consumed, "status": status,
            "signature_occurrences": counts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    container = subprocess.check_output(
        ["docker", "compose", "--profile", "geoserver", "ps", "-aq", "geoserver"],
        stderr=subprocess.DEVNULL, timeout=4,
    ).strip().decode("ascii")
    if not re.fullmatch("[0-9a-f]{12,64}", container) or args.since <= 0:
        return 1
    evidence = {
        "since_epoch_seconds": args.since,
        "logs": scan(["docker", "logs", "--since", str(args.since), "--tail", str(TAIL_LINES), container]),
        "jvm_argument_occurrences": jvm_flags(container),
    }
    args.output.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with args.output.open("x") as output:
        json.dump(evidence, output, indent=2)
        output.write("\n")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
