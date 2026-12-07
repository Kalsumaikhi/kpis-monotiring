"""Minimal streaming reader for single-file 7z archives (UNCTADstat bulk files).

UNCTADstat ships each bulk table as a ``.csv.7z`` holding one CSV. The standard library has
no 7z reader, but its ``lzma`` module decodes the raw LZMA/LZMA2 streams 7z uses, so this
module parses just enough of the 7z header to find that stream and decompresses it to disk in
chunks (never the whole member in memory).

Supported, as verified on UNCTADstat files 2026-12-02: one folder with one coder, LZMA2
(id 0x21) or LZMA (03 01 01), a plain (0x01) or LZMA-encoded (0x17) header, one file, an
optional CRC32 of the unpacked data (checked). Anything else (several files, BCJ filters,
encryption, solid multi-coder folders) raises ValueError, so a format change fails the run
with a clear error instead of producing a partial file.

Reference: 7-Zip's DOC/7zFormat.txt.
"""

from __future__ import annotations

import io
import lzma
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

SIGNATURE = b"7z\xbc\xaf\x27\x1c"
_K_END, _K_HEADER, _K_ARCHIVE_PROPS, _K_ADD_STREAMS, _K_MAIN_STREAMS = 0x00, 0x01, 0x02, 0x03, 0x04
_K_FILES, _K_PACK_INFO, _K_UNPACK_INFO, _K_SUBSTREAMS = 0x05, 0x06, 0x07, 0x08
_K_SIZE, _K_CRC, _K_FOLDER, _K_CODERS_UNPACK_SIZE, _K_NUM_UNPACK = 0x09, 0x0A, 0x0B, 0x0C, 0x0D
_K_NAME, _K_ENCODED_HEADER, _K_DUMMY = 0x11, 0x17, 0x19
_LZMA2, _LZMA = b"\x21", b"\x03\x01\x01"
_MAX_HEADER = 16 << 20
_CHUNK = 1 << 20


class _Buf:
    def __init__(self, data: bytes):
        self.d, self.i = data, 0

    def byte(self) -> int:
        if self.i >= len(self.d):
            raise ValueError("7z header truncated")
        b = self.d[self.i]
        self.i += 1
        return b

    def take(self, n: int) -> bytes:
        if n < 0 or self.i + n > len(self.d):
            raise ValueError("7z header truncated")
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


def _streams_info(b: _Buf) -> _Stream:
    pack_pos = pack_size = None
    coder = props = None
    unpack_size = None
    crc = None
    while True:
        prop = b.byte()
        if prop == _K_END:
            break
        if prop == _K_PACK_INFO:
            pack_pos = b.num()
            if b.num() != 1:
                raise ValueError("7z: only one packed stream is supported")
            while (p := b.byte()) != _K_END:
                if p == _K_SIZE:
                    pack_size = b.num()
                elif p == _K_CRC:
                    b.digests(1)
                else:
                    raise ValueError(f"7z: unexpected pack property {p}")
        elif prop == _K_UNPACK_INFO:
            if b.byte() != _K_FOLDER or b.num() != 1 or b.byte() != 0:
                raise ValueError("7z: only one inline folder is supported")
            if b.num() != 1:
                raise ValueError("7z: only one coder is supported")
            flags = b.byte()
            if flags & 0x10 or flags & 0x80:
                raise ValueError("7z: complex coders are not supported")
            coder = b.take(flags & 0x0F)
            props = b.take(b.num()) if flags & 0x20 else b""
            if b.byte() != _K_CODERS_UNPACK_SIZE:
                raise ValueError("7z: missing unpack size")
            unpack_size = b.num()
            while (p := b.byte()) != _K_END:
                if p == _K_CRC:
                    crc = b.digests(1)[0]
                else:
                    raise ValueError(f"7z: unexpected unpack property {p}")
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
    if None in (pack_pos, pack_size, coder, unpack_size):
        raise ValueError("7z: incomplete streams info")
    return _Stream(pack_pos, pack_size, coder, props, unpack_size, crc)


def _decompressor(coder: bytes, props: bytes) -> lzma.LZMADecompressor:
    if coder == _LZMA2:
        if len(props) != 1 or props[0] > 40:
            raise ValueError("7z: bad LZMA2 properties")
        p = props[0]
        dict_size = 0xFFFFFFFF if p == 40 else (2 | (p & 1)) << (p // 2 + 11)
        f = {"id": lzma.FILTER_LZMA2, "dict_size": dict_size}
    elif coder == _LZMA:
        if len(props) != 5:
            raise ValueError("7z: bad LZMA properties")
        d = props[0]
        f = {"id": lzma.FILTER_LZMA1, "dict_size": struct.unpack("<I", props[1:])[0],
             "lc": d % 9, "lp": (d // 9) % 5, "pb": d // 45}
    else:
        raise ValueError(f"7z: unsupported coder {coder.hex()}")
    return lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[f])


def _decode(src: BinaryIO, s: _Stream, out: BinaryIO) -> None:
    dec = _decompressor(s.coder, s.props)
    src.seek(32 + s.pack_pos)
    left, written, crc = s.pack_size, 0, 0
    while left > 0 or not dec.needs_input:
        data = src.read(min(left, _CHUNK)) if dec.needs_input else b""
        if dec.needs_input and not data:
            raise ValueError("7z: packed stream truncated")
        left -= len(data)
        chunk = dec.decompress(data, _CHUNK)
        written += len(chunk)
        if written > s.unpack_size:
            raise ValueError("7z: unpacked data is longer than declared")
        crc = zlib.crc32(chunk, crc)
        out.write(chunk)
        if dec.eof or written == s.unpack_size and left == 0 and dec.needs_input:
            break
    if written != s.unpack_size:
        raise ValueError("7z: unpacked data is shorter than declared")
    if s.crc is not None and crc != s.crc:
        raise ValueError("7z: CRC mismatch")


def _file_name(b: _Buf) -> str | None:
    if b.num() != 1:
        raise ValueError("7z: only single-file archives are supported")
    name = None
    while (p := b.byte()) != _K_END:
        size = b.num()
        data = b.take(size)
        if p == _K_NAME and data[:1] == b"\x00":
            name = data[1:].decode("utf-16-le").split("\x00")[0]
    return name


def extract_single(src: Path, dest: Path) -> str | None:
    """Decompress the one file in the 7z archive ``src`` to ``dest``; returns its name."""
    with open(src, "rb") as f:
        start = f.read(32)
        if len(start) < 32 or start[:6] != SIGNATURE:
            raise ValueError("not a 7z archive")
        off, size, _crc = struct.unpack("<QQI", start[12:32])
        if size > _MAX_HEADER:
            raise ValueError("7z header too large")
        f.seek(32 + off)
        header = f.read(size)
        if len(header) != size:
            raise ValueError("7z archive truncated")
        b = _Buf(header)
        kind = b.byte()
        if kind == _K_ENCODED_HEADER:
            s = _streams_info(b)
            if s.unpack_size > _MAX_HEADER:
                raise ValueError("7z header too large")
            buf = io.BytesIO()
            _decode(f, s, buf)
            b = _Buf(buf.getvalue())
            kind = b.byte()
        if kind != _K_HEADER:
            raise ValueError("7z: unexpected header")
        p = b.byte()
        if p == _K_ARCHIVE_PROPS:
            raise ValueError("7z: archive properties are not supported")
        if p == _K_ADD_STREAMS:
            raise ValueError("7z: additional streams are not supported")
        if p != _K_MAIN_STREAMS:
            raise ValueError("7z: archive has no data stream")
        s = _streams_info(b)
        name = _file_name(b) if b.byte() == _K_FILES else None
        with open(dest, "wb") as out:
            _decode(f, s, out)
        return name
