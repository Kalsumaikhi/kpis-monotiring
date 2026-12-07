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
    good = make_7z("a.csv", b"abc")
    blob = good.replace(b"\x21\x21\x01\x10", b"\x21\x22\x01\x10")  # unknown coder id 0x22
    with pytest.raises(ValueError, match="unsupported coder"):
        extract_single(_bad(tmp_path, blob), tmp_path / "o")

