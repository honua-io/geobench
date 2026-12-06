"""Compare mapped-layer count and extent on a disposable, bounded PostGIS instance."""

import argparse
import json
import statistics
import subprocess
import time
from contextlib import ExitStack


class Session:
    def __init__(self, container):
        self.process = subprocess.Popen(
            ["docker", "exec", "-i", container, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

    def send(self, sql):
        self.process.stdin.write(sql + ";\n\\echo END\n")
        self.process.stdin.flush()

    def read(self):
        rows = []
        for line in self.process.stdout:
            if line.rstrip("\n") == "END":
                return rows
            rows.append(line.rstrip("\n"))
        raise RuntimeError(f"psql stopped with status {self.process.wait()}")

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)
        self.process.stdout.close()


def compare(container):
    with ExitStack() as cleanup:
        first, second = Session(container), Session(container)
        cleanup.callback(second.close)
        cleanup.callback(first.close)
        first.send("""
            CREATE EXTENSION IF NOT EXISTS postgis;
            CREATE UNLOGGED TABLE places AS
              SELECT id, id % 100 AS tenant,
                     CASE WHEN id % 32 <> 0 THEN ST_SetSRID(ST_MakePoint(
                       (id * 37 % 36000) / 100.0 - 180, (id * 29 % 18000) / 100.0 - 90), 4326)
                     END AS geom
              FROM generate_series(1,100000) id;
            ALTER TABLE places ADD PRIMARY KEY(id);
            CREATE INDEX ON places(tenant);
            CREATE INDEX ON places USING gist(geom);
            VACUUM ANALYZE places
        """)
        first.read()
        for name, predicate in [
            ("all", "true"), ("one_tenant", "tenant = 1"),
            ("all_null_geometry", "id = 32"), ("empty", "tenant = -1"),
        ]:
            source = f" FROM places WHERE {predicate}"
            count = "SELECT count(*)" + source
            extent = "SELECT ST_Extent(geom)::text" + source + " AND geom IS NOT NULL"
            combined = "SELECT count(*), ST_Extent(geom)::text" + source
            samples = {"concurrent": [], "combined": []}
            for index in range(18):
                answer = {}
                for mode in (samples if index % 2 == 0 else reversed(samples)):
                    start = time.perf_counter()
                    if mode == "concurrent":
                        first.send(count)
                        second.send(extent)
                        answer[mode] = [first.read()[0], second.read()[0]]
                    else:
                        first.send(combined)
                        answer[mode] = first.read()[0].split("|")
                    elapsed = (time.perf_counter() - start) * 1000
                    if index >= 2:
                        samples[mode].append(elapsed)
                if answer["concurrent"] != answer["combined"]:
                    raise ValueError(f"{name}: {answer}")
            print(json.dumps({
                "case": name, "count_and_extent": answer["combined"],
                "median_ms": {k: round(statistics.median(v), 3) for k, v in samples.items()},
                "paired_median_ms_saved": round(statistics.median(
                    a - b for a, b in zip(samples["concurrent"], samples["combined"])
                ), 3),
                "samples_ms": {k: [round(x, 3) for x in v] for k, v in samples.items()},
            }), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="postgis/postgis@sha256:894f570c0cf0664ed5576a8fd5d5bfb8fb1b19d592885b686c3a88c8bd90c41f")
    image = parser.parse_args().image
    container = subprocess.check_output([
        "docker", "run", "--rm", "-d", "--network", "none", "--cpus", "2", "--memory", "512m",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image,
    ], text=True).strip()
    try:
        # The image starts a temporary socket-only server while installing extensions.
        for _ in range(90):
            ready = subprocess.run(["docker", "exec", container, "pg_isready", "-h", "127.0.0.1",
                                    "-U", "postgres"], capture_output=True, check=False)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("PostGIS did not finish initializing")
        compare(container)
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
