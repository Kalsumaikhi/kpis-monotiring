"""Minimal streaming reader for single-file 7z archives (UNCTADstat bulk files).

UNCTADstat ships each bulk table as a ``.csv.7z`` holding one CSV. The standard library has
no 7z reader, but its ``lzma`` module decodes the raw LZMA/LZMA2 streams 7z uses, so this
module parses just enough of the 7z header to find that stream and decompresses it to disk in
chunks (never the whole member in memory).

Supported, as verified on UNCTADstat files 2026-12-02: one folder with one coder, LZMA2
(id 0x21) or LZMA (03 01 01), a plain (0x01) or LZMA-encoded (0x17) header, one file, an
optional CRC32 of the unpacked data. Anything else (several files, BCJ filters, encryption,
multi-coder folders) raises ValueError, so a format change fails that series with a clear
error instead of producing a partial file.

Hardening (Task 5 review): the archive is untrusted input, so
- both header CRCs and the data CRC are checked, and every offset and size is checked
  against the file length before seeking;
- the declared unpacked size is capped (``max_size``) before decoding, and the bytes written
  are counted while decoding, so a decompression bomb stops early;
- the decoder's dictionary is bounded by the unpacked size, whatever the header declares;
- every failure is a ValueError (liblzma errors, bad seeks and overflows included), which
  callers turn into a per-series failure.

Reference: 7-Zip's DOC/7zFormat.txt.
"""

from __future__ import annotations

import io
import lzma
import os
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

SIGNATURE = b"7z\xbc\xaf\x27\x1c"
DEFAULT_MAX_SIZE = 2 << 30
_K_END, _K_HEADER, _K_ARCHIVE_PROPS, _K_ADD_STREAMS, _K_MAIN_STREAMS = 0x00, 0x01, 0x02, 0x03, 0x04
_K_FILES, _K_PACK_INFO, _K_UNPACK_INFO, _K_SUBSTREAMS = 0x05, 0x06, 0x07, 0x08
_K_SIZE, _K_CRC, _K_FOLDER, _K_CODERS_UNPACK_SIZE, _K_NUM_UNPACK = 0x09, 0x0A, 0x0B, 0x0C, 0x0D
_K_NAME, _K_ENCODED_HEADER = 0x11, 0x17
_LZMA2, _LZMA = b"\x21", b"\x03\x01\x01"
_START = 32  # signature header size; offsets in the archive count from its end
_MAX_HEADER = 16 << 20
_MIN_DICT = 1 << 12
_CHUNK = 1 << 20
_CORRUPT = (lzma.LZMAError, OSError, OverflowError, MemoryError, struct.error)


class _Buf:
    def __init__(self, data: bytes):
        self.d, self.i = data, 0

    def byte(self) -> int:
        if self.i >= len(self.d):
            raise ValueError("7z: header truncated")
        b = self.d[self.i]
        self.i += 1
        return b

    def take(self, n: int) -> bytes:
        if n < 0 or self.i + n > len(self.d):
            raise ValueError("7z: header truncated")
        b = self.d[self.i:self.i + n]
        self.i += n
        return b

    def num(self) -> int:
        first = self.byte()
        mask, value = 0x80, 0
        for i in range(8):
            if first & mask == 0:
                return value | ((first & (mask - 1)) << (8 * i))
            value |= self.byte() << (8 * i)
            mask >>= 1
        return value

    def bits(self, n: int) -> list[bool]:
        out, b, mask = [], 0, 0
        for _ in range(n):
            if mask == 0:
                b, mask = self.byte(), 0x80
            out.append(bool(b & mask))
            mask >>= 1
        return out

    def digests(self, n: int) -> list[int | None]:
        all_defined = self.byte()
        defined = [True] * n if all_defined else self.bits(n)
        return [struct.unpack("<I", self.take(4))[0] if d else None for d in defined]


@dataclass
class _Stream:
    pack_pos: int
    pack_size: int
    coder: bytes
    props: bytes
    unpack_size: int
    crc: int | None


def _pack_info(b: _Buf) -> tuple[int, int | None]:
    pack_pos = b.num()
    if b.num() != 1:
        raise ValueError("7z: only one packed stream is supported")
    pack_size = None
    while (p := b.byte()) != _K_END:
        if p == _K_SIZE:
            pack_size = b.num()
        elif p == _K_CRC:
            b.digests(1)
        else:
            raise ValueError(f"7z: unexpected pack property {p}")
    return pack_pos, pack_size


def _unpack_info(b: _Buf) -> tuple[bytes, bytes, int, int | None]:
    if b.byte() != _K_FOLDER:
        raise ValueError("7z: expected folder info")
    if b.num() != 1:
        raise ValueError("7z: only one folder is supported")
    if b.byte() != 0:
        raise ValueError("7z: external folder info is not supported")
    if b.num() != 1:
        raise ValueError("7z: only one coder per folder is supported")
    flags = b.byte()
    if flags & 0x10:
        raise ValueError("7z: coders with several streams are not supported")
    if flags & 0xC0:
        raise ValueError("7z: reserved coder flags are set")
    coder = b.take(flags & 0x0F)
    props = b.take(b.num()) if flags & 0x20 else b""
    if b.byte() != _K_CODERS_UNPACK_SIZE:
        raise ValueError("7z: missing unpack size")
    unpack_size = b.num()
    crc = None
    while (p := b.byte()) != _K_END:
        if p == _K_CRC:
            crc = b.digests(1)[0]
        else:
            raise ValueError(f"7z: unexpected unpack property {p}")
    return coder, props, unpack_size, crc


def _streams_info(b: _Buf) -> _Stream:
    pack_pos = pack_size = coder = unpack_size = None
    props = b""
    crc = None
    while (prop := b.byte()) != _K_END:
        if prop == _K_PACK_INFO:
            pack_pos, pack_size = _pack_info(b)
        elif prop == _K_UNPACK_INFO:
            coder, props, unpack_size, crc = _unpack_info(b)
        elif prop == _K_SUBSTREAMS:
            while (p := b.byte()) != _K_END:
                if p == _K_NUM_UNPACK:
                    if b.num() != 1:
                        raise ValueError("7z: only single-file archives are supported")
                elif p == _K_CRC:
                    crc = b.digests(1)[0]
                else:
                    raise ValueError(f"7z: unexpected substream property {p}")
        else:
            raise ValueError(f"7z: unexpected streams property {prop}")
    if pack_pos is None or pack_size is None or coder is None or unpack_size is None:
        raise ValueError("7z: incomplete streams info")
    return _Stream(pack_pos, pack_size, coder, props, unpack_size, crc)


def _decompressor(s: _Stream) -> lzma.LZMADecompressor:
    # A dictionary larger than the data is never used, so bound it by the unpacked size: a
    # header declaring a 4 GiB dictionary must not make liblzma reserve 4 GiB.
    cap = max(_MIN_DICT, s.unpack_size)
    if s.coder == _LZMA2:
        if len(s.props) != 1 or s.props[0] > 40:
            raise ValueError("7z: bad LZMA2 properties")
        p = s.props[0]
        dict_size = 0xFFFFFFFF if p == 40 else (2 | (p & 1)) << (p // 2 + 11)
        f = {"id": lzma.FILTER_LZMA2, "dict_size": max(_MIN_DICT, min(dict_size, cap))}
    elif s.coder == _LZMA:
        if len(s.props) != 5 or s.props[0] >= 9 * 5 * 5:
            raise ValueError("7z: bad LZMA properties")
        d = s.props[0]
        dict_size = struct.unpack("<I", s.props[1:])[0]
        f = {"id": lzma.FILTER_LZMA1, "dict_size": max(_MIN_DICT, min(dict_size, cap)),
             "lc": d % 9, "lp": (d // 9) % 5, "pb": d // 45}
    else:
        raise ValueError(f"7z: unsupported coder {s.coder.hex()}")
    return lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[f])


def _check_stream(s: _Stream, file_size: int, max_size: int) -> None:
    if _START + s.pack_pos + s.pack_size > file_size:
        raise ValueError("7z: packed stream lies outside the file")
    if s.unpack_size > max_size:
        raise ValueError(f"7z: unpacked size {s.unpack_size} is larger than the "
                         f"{max_size}-byte limit")


def _decode(src: BinaryIO, s: _Stream, out: BinaryIO) -> None:
    dec = _decompressor(s)
    src.seek(_START + s.pack_pos)
    left, written, crc = s.pack_size, 0, 0
    while True:
        if dec.needs_input:
            if left <= 0:
                break
            data = src.read(min(left, _CHUNK))
            if not data:
                raise ValueError("7z: packed stream truncated")
            left -= len(data)
        else:
            data = b""
        chunk = dec.decompress(data, _CHUNK)
        written += len(chunk)
        if written > s.unpack_size:
            raise ValueError("7z: unpacked data is longer than declared")
        crc = zlib.crc32(chunk, crc)
        out.write(chunk)
        if dec.eof:
            break
    if written != s.unpack_size:
        raise ValueError("7z: unpacked data is shorter than declared")
    if s.crc is not None and crc != s.crc:
        raise ValueError("7z: data CRC mismatch")


def _file_name(b: _Buf) -> str | None:
    if b.num() != 1:
        raise ValueError("7z: only single-file archives are supported")
    name = None
    while (p := b.byte()) != _K_END:
        data = b.take(b.num())
        if p == _K_NAME and data[:1] == b"\x00":
            raw = data[1:]
            if len(raw) % 2:
                raise ValueError("7z: bad file name")
            name = raw.decode("utf-16-le", errors="replace").split("\x00")[0]
    return name


def _read_header(f: BinaryIO, file_size: int, max_size: int) -> _Buf:
    start = f.read(_START)
    if len(start) < _START or start[:6] != SIGNATURE:
        raise ValueError("not a 7z archive")
    if struct.unpack("<I", start[8:12])[0] != zlib.crc32(start[12:32]):
        raise ValueError("7z: start header CRC mismatch")
    off, size, crc = struct.unpack("<QQI", start[12:32])
    if size > _MAX_HEADER:
        raise ValueError("7z: header too large")
    if _START + off + size > file_size:
        raise ValueError("7z: header lies outside the file")
    f.seek(_START + off)
    header = f.read(size)
    if len(header) != size:
        raise ValueError("7z: archive truncated")
    if zlib.crc32(header) != crc:
        raise ValueError("7z: next header CRC mismatch")
    b = _Buf(header)
    kind = b.byte()
    if kind == _K_ENCODED_HEADER:
        s = _streams_info(b)
        _check_stream(s, file_size, min(max_size, _MAX_HEADER))
        buf = io.BytesIO()
        _decode(f, s, buf)
        b = _Buf(buf.getvalue())
        kind = b.byte()
    if kind != _K_HEADER:
        raise ValueError("7z: unexpected header")
    return b


def extract_single(src: Path, dest: Path, max_size: int = DEFAULT_MAX_SIZE) -> str | None:
    """Decompress the one file in the 7z archive ``src`` to ``dest``; returns its name.

    Raises ValueError for anything malformed or unsupported, and when the declared unpacked
    size is above ``max_size`` (checked before decoding). ``dest`` is only created once the
    header checks pass; after a decode error it may hold partial data (callers discard it)."""
    with open(src, "rb") as f:
        try:
            file_size = os.fstat(f.fileno()).st_size
            b = _read_header(f, file_size, max_size)
            p = b.byte()
            if p == _K_ARCHIVE_PROPS:
                raise ValueError("7z: archive properties are not supported")
            if p == _K_ADD_STREAMS:
                raise ValueError("7z: additional streams are not supported")
            if p != _K_MAIN_STREAMS:
                raise ValueError("7z: archive has no data stream")
            s = _streams_info(b)
            name = _file_name(b) if b.byte() == _K_FILES else None
            _check_stream(s, file_size, max_size)
            _decompressor(s)  # property errors before dest is created
        except _CORRUPT:
            raise ValueError("7z: corrupt data") from None
        with open(dest, "wb") as out:
            try:
                _decode(f, s, out)
            except (lzma.LZMAError, OverflowError, MemoryError, struct.error):
                raise ValueError("7z: corrupt data") from None
        return name
