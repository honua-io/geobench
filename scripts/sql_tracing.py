"""Log every PostgreSQL statement for one diagnostic window, then restore the settings."""

import secrets
import subprocess
import time
from contextlib import contextmanager
from datetime import UTC, datetime

LOG_DEADLINE_SECONDS = 60


def psql(run, database, statement):
    return run("docker", "exec", database, "psql", "-U", "geobench", "-d", "geobench", "-c", statement)


def apply_settings(run, database, settings):
    for name, value in settings.items():
        psql(run, database, f"ALTER SYSTEM SET {name}={value}")
    psql(run, database, "SELECT pg_reload_conf()")


def complete_log(run, database, read_log):
    """Read the log up to a new end line. Docker can show the newest entries late, so repeat until it is there."""
    end = f"geobench trace end {secrets.token_hex(16)}"
    psql(run, database, f"DO $$ BEGIN RAISE LOG '%', '{end}'; END $$")
    deadline = time.monotonic() + LOG_DEADLINE_SECONDS
    while True:
        log = read_log()
        lines = log.splitlines(keepends=True)
        for number, line in enumerate(lines):
            if line.rstrip().endswith(f"LOG:  {end}"):
                return "".join(lines[:number]), True
        if time.monotonic() > deadline:
            return log, False
        time.sleep(0.25)


@contextmanager
def traced_statements(run, database, output, enabled, restored):
    """Write the database log of the enclosed requests to output, even when they fail."""
    try:
        apply_settings(run, database, enabled)
        since = datetime.now(UTC).isoformat()

        def read_log():
            return run("docker", "logs", "--since", since, database, stderr=subprocess.STDOUT)

        try:
            yield
        except BaseException:
            output.write_text(read_log())
            raise
        log, complete = complete_log(run, database, read_log)
        output.write_text(log)
        if not complete:
            raise TimeoutError(f"The database log was still incomplete after {LOG_DEADLINE_SECONDS} seconds")
    finally:
        apply_settings(run, database, restored)
