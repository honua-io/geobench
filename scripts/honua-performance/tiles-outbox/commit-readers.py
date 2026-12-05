"""Run a matched edit-commit probe on an isolated PostGIS database. Writes JSON to stdout."""
import argparse
import json
import math
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

IMAGE = "postgis/postgis@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6"
SERVER_COMMIT = "50f4db394ada0525e179295a8ed4205fe253805c"
EDITS = r"""\set id random(1, 10000)
BEGIN;
UPDATE features SET revision=revision+1 WHERE objectid=:id;
{start}
INSERT INTO honua.feature_change_outbox
    (service_id,layer_id,object_id,operation,protocol,request_id,event_id,event_payload,
     operation_instance_id,correlation_id,audit_id,proposal_id)
VALUES ('probe',1,:id,'update','probe','request',currval('honua.sync_generation')::text,
        '{{}}','op','corr','audit','prop');
UPDATE honua.feature_changes
SET event_id=currval('honua.sync_generation')::text,
    operation_instance_id='op',correlation_id='corr',audit_id='audit',proposal_id='prop'
WHERE generation=currval('honua.sync_generation') AND layer_id=1 AND objectid=:id;
{end}
COMMIT;
"""
READS = r"""\set id random(1, 9985)
SELECT objectid, revision, ST_X(geom), ST_Y(geom) FROM features
WHERE objectid >= :id ORDER BY objectid LIMIT 16;
"""
SEED = """
CREATE SCHEMA honua;
CREATE TABLE features (
  objectid bigint PRIMARY KEY, layer_id integer NOT NULL DEFAULT 1,
  revision integer NOT NULL DEFAULT 0, geom geometry(Point,4326) NOT NULL
) WITH (fillfactor=85);
"""
RESET = """
TRUNCATE features, honua.feature_changes, honua.feature_change_outbox RESTART IDENTITY;
ALTER TABLE features DISABLE TRIGGER trigger_track_feature_changes;
INSERT INTO features(objectid, geom)
SELECT i, ST_SetSRID(ST_Point(-120+(i%100)*0.001,35+(i/100)*0.001),4326)
FROM generate_series(1,10000) i;
ALTER TABLE features ENABLE TRIGGER trigger_track_feature_changes;
ALTER SEQUENCE honua.sync_generation RESTART WITH 1;
ANALYZE features;
"""
CHECK = """
SELECT (SELECT sum(revision) FROM features), (SELECT count(*) FROM honua.feature_changes),
       (SELECT count(*) FROM honua.feature_change_outbox), count(*)
FROM honua.feature_changes c JOIN honua.feature_change_outbox o ON o.event_id=c.event_id
WHERE c.objectid=o.object_id AND c.layer_id=o.layer_id AND c.operation=2
AND c.operation_instance_id=o.operation_instance_id AND c.operation_instance_id='op'
AND c.correlation_id=o.correlation_id AND c.correlation_id='corr'
AND c.audit_id=o.audit_id AND c.audit_id='audit'
AND c.proposal_id=o.proposal_id AND c.proposal_id='prop';
"""


def run(*argv, stdin=None):
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, check=True).stdout.strip()


def measure(container, repo):
    def docker(*argv, stdin=None):
        return run("docker", "exec", "-i", container, *argv, stdin=stdin)

    def sql(statement):
        return docker("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", stdin=statement)

    def migration(filename):
        return run("git", "-C", repo, "show", f"{SERVER_COMMIT}:src/Honua.Server/Migrations/{filename}.sql")

    sql(SEED)
    sql(migration("012_AddReplicationDurability"))
    sql(migration("024_CreateFeatureChangeOutbox"))
    sql(migration("110_PreserveGovernedLineage").split("ALTER TABLE honua.alert_events")[0])
    for name, script in {
        "reader": READS,
        "sequential": EDITS.format(start="", end=""),
        "batched": EDITS.format(start=r"\startpipeline", end=r"\endpipeline"),
    }.items():
        docker("sh", "-c", 'cat > "$1"', "sh", f"/tmp/{name}.sql", stdin=script)
    result = {"image": IMAGE, "server_schema_revision": SERVER_COMMIT,
              "versions": sql("SELECT version(),postgis_lib_version();"), "runs": []}
    common = ["pgbench", "-n", "-M", "extended", "--random-seed=42", "-U", "postgres", "-j", "1", "-l"]
    for number, profile in enumerate(("sequential", "batched", "batched", "sequential",
                                      "batched", "sequential", "sequential", "batched"), 1):
        sql(RESET)
        prefix = f"/tmp/reads{number}."
        reader = subprocess.Popen(["docker", "exec", container, *common, "-c", "2", "-T", "14", "-R", "100",
                                   "--log-prefix", prefix, "-f", "/tmp/reader.sql", "postgres"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(2)
        writer = docker(*common, "-c", "1", "-T", "9", "--log-prefix", f"/tmp/edits{number}.",
                        "-f", f"/tmp/{profile}.sql", "postgres")
        reads_out, reads_err = reader.communicate(timeout=45)
        if reader.returncode or "number of failed transactions: 0 " not in reads_out:
            raise RuntimeError(reads_out + reads_err)
        if "number of failed transactions: 0 " not in writer:
            raise RuntimeError(writer)
        count = int(re.search(r"number of transactions actually processed: (\d+)", writer)[1])
        tps = float(re.search(r"tps = ([\d.]+) ", writer)[1])

        def logs(kind, run_number):
            lines = docker("sh", "-c", 'cat "$1"*', "sh", f"/tmp/{kind}{run_number}.")
            return [tuple(map(int, line.split()[:6])) for line in lines.splitlines()]

        writes = logs("edits", number)
        start_us = writes[0][4] * 1_000_000 + writes[0][5] - writes[0][2]
        end_us = writes[-1][4] * 1_000_000 + writes[-1][5]
        reads = [row for row in logs("reads", number) if start_us <= row[4]*1_000_000 + row[5] <= end_us]
        counts = [int(value) for value in sql(CHECK).split("|")]
        if counts != [count]*4 or len(writes) != count or not reads:
            raise RuntimeError(f"verification failed: {counts=}, {count=}, {len(writes)=}, {len(reads)=}")

        def p95(rows):
            return sorted(row[2] for row in rows)[math.ceil(0.95*len(rows))-1] / 1000

        row = {"arm": profile, "commits": count, "writer_p95_ms": p95(writes), "commits_per_second": tps,
               "overlapping_reads": len(reads), "reader_p95_ms_including_schedule_lag": p95(reads)}
        result["runs"].append(row)
        print(json.dumps(row), file=sys.stderr, flush=True)
    result["median_by_arm"] = {
        profile: {metric: statistics.median(row[metric] for row in result["runs"] if row["arm"] == profile)
                  for metric in ("writer_p95_ms", "commits_per_second", "reader_p95_ms_including_schedule_lag")}
        for profile in ("sequential", "batched")}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server_repo", type=Path, help="Honua Server git checkout containing the pinned schema")
    args = parser.parse_args()
    container = run("docker", "run", "-d", "--pull=never", "--network=none", "--cpus=1", "--memory=512m",
                    "--memory-swap=512m", "--tmpfs", "/var/lib/postgresql/data:rw,size=240m",
                    "-e", "POSTGRES_HOST_AUTH_METHOD=trust", IMAGE)
    try:
        for _ in range(90):
            ready = subprocess.run(["docker", "exec", container, "sh", "-c",
                                    'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres'], check=False)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("PostGIS did not become ready")
        print(json.dumps(measure(container, args.server_repo), indent=2))
    finally:
        run("docker", "rm", "-fv", container)


if __name__ == "__main__":
    main()
