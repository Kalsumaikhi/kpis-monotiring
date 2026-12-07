"""Test helper: write single-file 7z archives (UNCTADstat's shape, plus variants for the
reader's other paths and for adversarial cases)."""

import lzma
import struct
import zlib

LZMA2, LZMA1 = b"\x21", b"\x03\x01\x01"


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


def compress(data: bytes, coder: bytes = LZMA2) -> tuple[bytes, bytes]:
    """(packed stream, coder properties)."""
    if coder == LZMA2:
        f = {"id": lzma.FILTER_LZMA2, "dict_size": 1 << 20}
        return lzma.compress(data, format=lzma.FORMAT_RAW, filters=[f]), bytes([16])
    f = {"id": lzma.FILTER_LZMA1, "dict_size": 1 << 16, "lc": 3, "lp": 0, "pb": 2}
    props = bytes([(2 * 5 + 0) * 9 + 3]) + struct.pack("<I", 1 << 16)
    return lzma.compress(data, format=lzma.FORMAT_RAW, filters=[f]), props


def _streams(pack_pos: int, pack_size: int, coder: bytes, props: bytes, unpack_size: int,
             crc: int | None) -> bytes:
    crcpart = (b"\x0a\x01" + struct.pack("<I", crc)) if crc is not None else b""
    return (b"\x06" + _num(pack_pos) + _num(1) + b"\x09" + _num(pack_size) + b"\x00"
            + b"\x07\x0b" + _num(1) + b"\x00" + _num(1)
            + bytes([len(coder) | 0x20]) + coder + _num(len(props)) + props
            + b"\x0c" + _num(unpack_size) + crcpart + b"\x00"
            + b"\x00")


def _start(off: int, header: bytes, *, header_crc: int | None = None,
           start_crc: int | None = None) -> bytes:
    hcrc = zlib.crc32(header) if header_crc is None else header_crc
    tail = struct.pack("<QQI", off, len(header), hcrc)
    scrc = zlib.crc32(tail) if start_crc is None else start_crc
    return b"7z\xbc\xaf\x27\x1c\x00\x04" + struct.pack("<I", scrc) + tail


def build(packed: bytes, unpack_size: int, crc: int | None, *, coder: bytes = LZMA2,
          props: bytes = bytes([16]), pack_pos: int = 0, hdr_off: int | None = None,
          name: str = "a.csv", header_crc: int | None = None,
          start_crc: int | None = None, raw_names: bytes | None = None) -> bytes:
    """A plain-header archive with every field settable (adversarial cases)."""
    names = b"\x00" + name.encode("utf-16-le") + b"\x00\x00"
    if raw_names is not None:
        names = raw_names
    header = (b"\x01\x04" + _streams(pack_pos, len(packed), coder, props, unpack_size, crc)
              + b"\x05" + _num(1) + b"\x11" + _num(len(names)) + names + b"\x00" + b"\x00")
    off = len(packed) if hdr_off is None else hdr_off
    return _start(off, header, header_crc=header_crc, start_crc=start_crc) + packed + header


def make_7z(name: str, data: bytes, coder: bytes = LZMA2, encoded_header: bool = False) -> bytes:
    packed, props = compress(data, coder)
    if not encoded_header:
        return build(packed, len(data), zlib.crc32(data), coder=coder, props=props, name=name)
    names = b"\x00" + name.encode("utf-16-le") + b"\x00\x00"
    header = (b"\x01\x04" + _streams(0, len(packed), coder, props, len(data), zlib.crc32(data))
              + b"\x05" + _num(1) + b"\x11" + _num(len(names)) + names + b"\x00" + b"\x00")
    hpacked, hprops = compress(header, LZMA1)  # 7-Zip packs headers with LZMA
    encoded = b"\x17" + _streams(len(packed), len(hpacked), LZMA1, hprops, len(header),
                                 zlib.crc32(header))
    return _start(len(packed) + len(hpacked), encoded) + packed + hpacked + encoded
