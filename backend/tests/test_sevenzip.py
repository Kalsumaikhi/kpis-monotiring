from pathlib import Path

import pytest

from app.connectors.sevenzip import extract_single
from tests.sevenzip_util import make_7z

FX = Path(__file__).parent / "fixtures" / "unctad"


def test_real_unctad_file(tmp_path):
    out = tmp_path / "out.csv"
    assert extract_single(FX / "US_ShipScrapping.7z", out) == "US_ShipScrapping.csv"
    text = out.read_text(encoding="utf-8")
    assert text.startswith("Year,Economy,Economy Label,Gross Tonnage,")
    assert len(text.splitlines()) == 1242


@pytest.mark.parametrize("size", [0, 10, 300_000])
def test_round_trip(tmp_path, size):
    data = bytes((i * 7) % 251 for i in range(size))
    src = tmp_path / "a.7z"
    src.write_bytes(make_7z("a.csv", data))
    out = tmp_path / "a.csv"
    assert extract_single(src, out) == "a.csv"
    assert out.read_bytes() == data


def _bad(tmp_path, blob: bytes) -> Path:
    p = tmp_path / "bad.7z"
    p.write_bytes(blob)
    return p


def test_not_7z(tmp_path):
    with pytest.raises(ValueError, match="not a 7z"):
        extract_single(_bad(tmp_path, b"<!DOCTYPE html><html></html>" * 3), tmp_path / "o")


def test_truncated(tmp_path):
    blob = make_7z("a.csv", b"x" * 5000)
    with pytest.raises(ValueError):
        extract_single(_bad(tmp_path, blob[:-10]), tmp_path / "o")


def test_crc_mismatch(tmp_path):
    good = make_7z("a.csv", b"hello world, hello world")
    i = good.index(b"\x0a\x01") + 2  # the data CRC in the header
    blob = good[:i] + bytes([good[i] ^ 0xFF]) + good[i + 1:]
    with pytest.raises(ValueError, match="CRC"):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")


def test_unsupported_coder(tmp_path):
    packed, _ = compress(b"abc")
    blob = build(packed, 3, None, coder=b"\x22")  # an unknown coder id
    with pytest.raises(ValueError, match="unsupported coder"):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")



# --- review round 1: other reader paths and adversarial archives (reviewer's adv7z/fuzz7z) ---

import random  # noqa: E402
import struct  # noqa: E402
import zlib  # noqa: E402

from tests.sevenzip_util import LZMA1, build, compress  # noqa: E402

SMALL = b"x" * 100


def _small(coder=None):
    return compress(SMALL, coder) if coder else compress(SMALL)


@pytest.mark.parametrize("coder", [None, LZMA1])
@pytest.mark.parametrize("encoded", [False, True])
def test_lzma1_and_encoded_header_paths(tmp_path, coder, encoded):
    data = b"Year,Economy\n" + b"2024,276\n" * 2000
    src = _bad(tmp_path, make_7z("a.csv", data, coder=coder or b"\x21", encoded_header=encoded))
    out = tmp_path / "a.csv"
    assert extract_single(src, out) == "a.csv"
    assert out.read_bytes() == data


def test_declared_size_above_max_is_rejected_before_decoding(tmp_path):
    data = b"\0" * 50_000
    src = _bad(tmp_path, make_7z("a.csv", data))
    with pytest.raises(ValueError, match="larger than"):
        extract_single(src, tmp_path / "o", max_size=10_000)
    assert not (tmp_path / "o").exists()
    assert extract_single(src, tmp_path / "o", max_size=50_000) == "a.csv"


def test_declared_huge_real_small(tmp_path):
    packed, _ = _small()
    with pytest.raises(ValueError, match="larger than"):
        extract_single(_bad(tmp_path, build(packed, 1 << 63, None)), tmp_path / "o")


@pytest.mark.parametrize("declared", [99, 101])
def test_declared_size_mismatch(tmp_path, declared):
    packed, _ = _small()
    with pytest.raises(ValueError, match="(longer|shorter) than declared"):
        extract_single(_bad(tmp_path, build(packed, declared, None)), tmp_path / "o")


@pytest.mark.parametrize("off", [(1 << 64) - 1, (1 << 63) - 100, 10_000])
def test_next_header_offset_outside_the_file(tmp_path, off):
    good = make_7z("a.csv", b"abc,def\n" * 10)
    tail = struct.pack("<QQI", off, 10, 0)
    blob = good[:8] + struct.pack("<I", zlib.crc32(tail)) + tail + good[32:]
    with pytest.raises(ValueError, match="outside the file"):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")


@pytest.mark.parametrize("pack_pos", [(1 << 64) - 40, 1 << 62, 50])
def test_pack_position_outside_the_file(tmp_path, pack_pos):
    packed, _ = _small()
    blob = build(packed, 100, zlib.crc32(SMALL), pack_pos=pack_pos, hdr_off=len(packed))
    with pytest.raises(ValueError, match="outside the file"):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")


@pytest.mark.parametrize("field", ["start", "next"])
def test_header_crcs_are_checked(tmp_path, field):
    packed, _ = _small()
    kw = {"start_crc": 0} if field == "start" else {"header_crc": 0}
    with pytest.raises(ValueError, match="header CRC"):
        extract_single(_bad(tmp_path, build(packed, 100, zlib.crc32(SMALL), **kw)),
                       tmp_path / "o")


@pytest.mark.parametrize("props", [bytes([41]), bytes([40]), bytes([39])])
def test_lzma2_dictionary_props(tmp_path, props):
    packed, _ = _small()
    blob = build(packed, 100, zlib.crc32(SMALL), props=props)
    if props[0] > 40:
        with pytest.raises(ValueError, match="LZMA2 properties"):
            extract_single(_bad(tmp_path, blob), tmp_path / "o")
    else:  # a huge declared dictionary is bounded by the unpacked size
        assert extract_single(_bad(tmp_path, blob), tmp_path / "o") == "a.csv"


def test_lzma1_props(tmp_path):
    packed, props = _small(LZMA1)
    huge = props[:1] + struct.pack("<I", 0xFFFFFFFF)
    blob = build(packed, 100, zlib.crc32(SMALL), coder=LZMA1, props=huge)
    assert extract_single(_bad(tmp_path, blob), tmp_path / "o") == "a.csv"
    bad = bytes([255]) + props[1:]
    with pytest.raises(ValueError, match="LZMA properties"):
        extract_single(_bad(tmp_path, build(packed, 100, None, coder=LZMA1, props=bad)),
                       tmp_path / "o")


def test_corrupt_stream_is_a_value_error(tmp_path):
    blob = build(random.Random(1).randbytes(5000), 1000, None)
    with pytest.raises(ValueError, match="corrupt data"):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")


def test_tampered_stream_without_crc_never_escapes_as_another_error(tmp_path):
    packed, _ = _small()
    try:
        extract_single(_bad(tmp_path, build(packed[:-3] + b"\0\0\0", 100, None)),
                       tmp_path / "o")
    except ValueError:
        pass


def test_odd_length_name(tmp_path):
    packed, _ = _small()
    blob = build(packed, 100, zlib.crc32(SMALL), raw_names=b"\x00a\x00\x00")
    with pytest.raises(ValueError):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")


def test_fuzz_only_value_errors(tmp_path):
    seeds = [(FX / "US_ShipScrapping.7z").read_bytes(),
             make_7z("a.csv", random.Random(3).randbytes(2000) + b"abc" * 2000)]
    rng = random.Random(42)
    src, out = tmp_path / "a.7z", tmp_path / "o"
    for _ in range(600):
        b = bytearray(rng.choice(seeds))
        for _ in range(rng.randint(1, 4)):
            mode = rng.random()
            if mode < 0.6:
                i = rng.randrange(len(b))
            elif mode < 0.85:
                i = rng.randrange(32) if rng.random() < .5 else len(b) - 1 - rng.randrange(200)
            else:
                del b[rng.randrange(1, len(b)):]
                continue
            b[i] = rng.randrange(256)
        src.write_bytes(bytes(b))
        try:
            extract_single(src, out)
        except ValueError:
            pass
