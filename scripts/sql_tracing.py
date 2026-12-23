"""Log every PostgreSQL statement for one diagnostic window, then restore the settings."""

import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime


def psql(run, database, statement):
    return run("docker", "exec", database, "psql", "-U", "geobench", "-d", "geobench", "-c", statement)


def apply_settings(run, database, settings):
    for name, value in settings.items():
        psql(run, database, f"ALTER SYSTEM SET {name}={value}")
    psql(run, database, "SELECT pg_reload_conf()")


@contextmanager
def traced_statements(run, database, output, enabled, restored):
    """Write the database log of the enclosed requests to output, even when they fail."""
    try:
        apply_settings(run, database, enabled)
        since = datetime.now(UTC).isoformat()
        try:
            yield
        finally:
            output.write_text(run("docker", "logs", "--since", since, database, stderr=subprocess.STDOUT))
    finally:
        apply_settings(run, database, restored)
