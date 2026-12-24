"""Generate the small-fixture binaries consumed by k6 point-counts.js and fixture-lookup.js."""

import hashlib
import os
import re
import sys
import tempfile
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from decimal import Decimal
from pathlib import Path

from point_query_evidence import SMALL

CATEGORIES = ("park", "building", "road", "bridge", "water",
              "forest", "farm", "commercial", "residential", "industrial")
STRIP_MICRODEGREES = 100_000  # as in fixture-lookup.js
POINT = re.compile(r"SRID=4326;POINT\((-?[0-9.]+) (-?[0-9.]+)\)")


def fixture(data):
    if hashlib.sha256(data).hexdigest() != SMALL:
        raise ValueError("Point fixture differs from the pinned campaign data")
    count = 0
    for line in data.decode("utf8").splitlines():
        if not line.startswith("feature_"):
            continue
        count += 1
        fields = line.split("\t")
        coords = POINT.fullmatch(fields[10])
        if not coords or fields[0] != f"feature_{count}":
            raise ValueError("Unexpected point row in pinned SQL")
        x, y = (Decimal(v) * 1_000_000 for v in coords.groups())
        temp = Decimal(fields[4]) * 100
        if any(v != int(v) for v in (x, y, temp)):
            raise ValueError("Unexpected coordinate or temperature precision")
        yield int(x), int(y), fields[1], int(temp)
    if count != 100_000:
        raise ValueError("Unexpected number of point rows")


def build(rows):
    """Encode exact category, temperature and inclusive rectangular counts.

    Use a wavelet matrix on the Y ranks in X order. Each level stably
    partitions the ranks by one bit, and stores the zero count and one
    prefix sums at 32-bit word boundaries. One range query then needs only
    two traversals of 17 levels, even for the widest windows.
    """
    points, temperatures, categories = [], [], Counter()
    for x, y, category, temperature in rows:
        points.append((x, y))
        temperatures.append(temperature)
        categories[category] += 1
    if not points or categories.keys() - set(CATEGORIES):
        raise ValueError("Empty point set or unknown category")
    n = len(points)
    levels = n.bit_length()
    data = array("i", [n, levels])
    data.extend(categories[key] for key in CATEGORIES)
    temperatures.sort()
    for low in range(-2000, 4001, 10):
        data.append(bisect_right(temperatures, low + 1000) - bisect_left(temperatures, low))
    points.sort()
    ys = sorted(y for _, y in points)
    data.extend(x for x, _ in points)
    data.extend(ys)
    ranks = [bisect_left(ys, y) for _, y in points]
    for bit in reversed(range(levels)):
        zeros, ones = [], []
        level = len(data)
        data.append(0)
        # Include a sentinel word when n is a multiple of 32 for rank(n).
        for start in range(0, n + 1, 32):
            data.append(len(ones))
            word = 0
            for pos, rank in enumerate(ranks[start:start + 32]):
                if rank & (1 << bit):
                    word |= 1 << pos
                    ones.append(rank)
                else:
                    zeros.append(rank)
            data.append(word if word < 1 << 31 else word - (1 << 32))
        data[level] = len(zeros)
        ranks = zeros + ones
    return little_endian(data)


def little_endian(data):
    if data.itemsize != 4:
        raise ValueError("Point fixtures require 32-bit integers")
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def positions(rows):
    """Encode longitude and latitude in microdegrees by feature number, then the numbers by longitude strip and latitude."""
    points = [(x, y) for x, y, *_ in rows]
    ranked = sorted(range(1, len(points) + 1),
                    key=lambda number: (points[number - 1][0] // STRIP_MICRODEGREES, points[number - 1][1], number))
    return little_endian(array("i", [*(value for point in points for value in point), *ranked]))


def write_payload(output, payload):
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        temp.write(payload)
    try:
        # k6 reads the bind mount as an unprivileged user.
        os.chmod(temp.name, 0o644)
        os.replace(temp.name, output)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    print(f"{output.name} sha256: {hashlib.sha256(payload).hexdigest()}")


def generate(source, directory):
    rows = list(fixture(source.read_bytes()))
    write_payload(directory / "point-counts.bin", build(rows))
    write_payload(directory / "point-positions.bin", positions(rows))


if __name__ == "__main__":
    generate(Path(sys.argv[1]), Path(sys.argv[2]))
