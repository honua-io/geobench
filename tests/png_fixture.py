"""Complete PNG used by binary checks without requiring Pillow."""

import struct
import zlib


def transparent_png():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", 256, 256, 8, 6, 0, 0, 0)
    scanlines = bytes((1 + 4 * 256) * 256)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))
