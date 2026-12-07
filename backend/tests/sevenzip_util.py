"""Test helper: write a single-file 7z archive (LZMA2, plain header), as UNCTADstat ships."""

import lzma
import struct
import zlib


def _num(v: int) -> bytes:
    """7z variable-length number."""
    for n in range(9):
        if n == 8 or v < (1 << (7 * (n + 1))):
            break
    if n == 0:
        return bytes([v])
    if n == 8:
        return b"\xff" + v.to_bytes(8, "little")
    high = v >> (8 * n)
    first = (0xFF << (8 - n)) & 0xFF | high
    return bytes([first]) + (v & ((1 << (8 * n)) - 1)).to_bytes(n, "little")


def make_7z(name: str, data: bytes) -> bytes:
    packed = lzma.compress(data, format=lzma.FORMAT_RAW,
                           filters=[{"id": lzma.FILTER_LZMA2, "dict_size": 1 << 20}])
    crc = zlib.crc32(data)
    names = b"\x00" + name.encode("utf-16-le") + b"\x00\x00"
    header = (
        b"\x01\x04"
        + b"\x06" + _num(0) + _num(1) + b"\x09" + _num(len(packed)) + b"\x00"
        + b"\x07\x0b" + _num(1) + b"\x00" + _num(1) + b"\x21\x21" + _num(1) + bytes([16])
        + b"\x0c" + _num(len(data)) + b"\x0a\x01" + struct.pack("<I", crc) + b"\x00"
        + b"\x00"
        + b"\x05" + _num(1) + b"\x11" + _num(len(names)) + names + b"\x00"
        + b"\x00"
    )
    tail = struct.pack("<QQI", len(packed), len(header), zlib.crc32(header))
    start = b"7z\xbc\xaf\x27\x1c\x00\x04" + struct.pack("<I", zlib.crc32(tail)) + tail
    return start + packed + header
