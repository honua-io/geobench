"""Stage a single immutable GeoTIFF for both raster adapters, including resumed runs."""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(results, source=None):
    target = results / "bench_raster.tif"
    receipt = results / "raster-source.sha256"
    if target.exists():
        digest = sha256(target)
        if source is not None and sha256(source) != digest:
            raise ValueError("Supplied GeoTIFF differs from the file in the results directory")
    else:
        if receipt.exists():
            raise ValueError("Previously recorded raster fixture is missing from the results directory")
        with tempfile.TemporaryDirectory(dir=results) as temp:
            staged = Path(temp) / target.name
            if source is None:
                generator = Path(__file__).resolve().parents[1] / "data/small/generate_raster.py"
                subprocess.run([sys.executable, str(generator), str(staged)], check=True)
            else:
                shutil.copyfile(source, staged)
            digest = sha256(staged)
            staged.replace(target)
    record = f"{digest}  {target.name}\n"
    if receipt.exists() and receipt.read_text() != record:
        raise ValueError("Raster fixture SHA-256 differs from the previous run receipt")
    receipt.write_text(record)
    print(f"Raster fixture {target} (SHA-256 {digest})")


if __name__ == "__main__":
    supplied = os.environ.get("GEOBENCH_RASTER_PATH")
    prepare(Path(sys.argv[1]), Path(supplied) if supplied else None)
