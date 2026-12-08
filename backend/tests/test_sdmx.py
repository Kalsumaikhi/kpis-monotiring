import io
from pathlib import Path

import pytest

from app.connectors import sdmx

FX = Path(__file__).parent / "fixtures" / "oecd"


def _read(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


def test_layout_sdmx_csv_1():
    lay = sdmx.layout(_read("cli.csv").splitlines()[0].split(","))
    # the indicator dimension (MEASURE) is not repeated in dims
    assert lay.dims == ["FREQ", "UNIT_MEASURE", "ACTIVITY", "ADJUSTMENT",
                        "TRANSFORMATION", "TIME_HORIZ", "METHODOLOGY"]
    assert lay.indicator_dim == "MEASURE"


def test_layout_ref_area_not_first_and_attributes_after_obs_value():
    # QNA: REF_AREA is the third dimension; NAAG: SECTOR, TRANSACTION, ... come after OBS_VALUE,
    # so they are attributes, not dimensions (SDMX-CSV: dimensions, OBS_VALUE, attributes)
    qna = sdmx.layout(_read("qna.csv").splitlines()[0].split(","))
    assert "REF_AREA" not in qna.dims and qna.dims[:2] == ["FREQ", "ADJUSTMENT"]
    assert qna.indicator_dim == "TRANSACTION"
    naag = sdmx.layout(_read("naag.csv").splitlines()[0].split(","))
    assert naag.dims == ["FREQ", "UNIT_MEASURE", "CHAPTER"]
    assert naag.indicator_dim == "MEASURE"


def test_layout_sdmx_csv_2():
    lay = sdmx.layout(["STRUCTURE", "STRUCTURE_ID", "ACTION", "REF_AREA", "FREQ", "MEASURE",
                       "TIME_PERIOD", "OBS_VALUE", "UNIT_MULT"])
    assert lay.dims == ["FREQ"]


@pytest.mark.parametrize("header", [
    ["<!DOCTYPE html>"],
    ["DATAFLOW", "FREQ", "TIME_PERIOD", "OBS_VALUE"],          # no REF_AREA
    ["DATAFLOW", "REF_AREA", "OBS_VALUE"],                     # no TIME_PERIOD
    ["DATAFLOW", "REF_AREA", "TIME_PERIOD"],                   # no OBS_VALUE
    ["STRUCTURE", "STRUCTURE_ID", "STRUCTURE_NAME", "ACTION", "REF_AREA", "Reference area",
     "TIME_PERIOD", "Time period", "OBS_VALUE", "Observation value"],  # label columns
])
def test_layout_rejects(header):
    with pytest.raises(ValueError):
        sdmx.layout(header)


def test_rows_cli():
    rows = list(sdmx.rows(io.StringIO(_read("cli.csv")), "S1"))
    assert len(rows) == 7
    r = rows[0]
    assert (r.dataset, r.indicator, r.country, r.period, r.value) == (
        "S1", "S1|LI", "USA", "2025-08", "99.53802")
    assert dict(r.dims) == {"FREQ": "M", "UNIT_MEASURE": "IX", "ACTIVITY": "_Z",
                            "ADJUSTMENT": "AA", "TRANSFORMATION": "IX", "TIME_HORIZ": "_Z",
                            "METHODOLOGY": "H", "UNIT_MULT": "0"}
    assert {r.indicator for r in rows} == {"S1|LI", "S1|BCICP"}


def test_rows_unit_mult_and_skip_empty_values():
    text = _read("naag.csv")
    lines = text.splitlines()
    # an observation without a value gives no row
    lines.append(lines[1].replace("3558.04446689065", "").replace(",2023,", ",2022,"))
    rows = list(sdmx.rows(io.StringIO("\n".join(lines)), "N"))
    assert len(rows) == 6
    assert all(dict(r.dims)["UNIT_MULT"] == "9" for r in rows)


def test_rows_deterministic():
    a = list(sdmx.rows(io.StringIO(_read("qna.csv")), "Q"))
    b = list(sdmx.rows(io.StringIO(_read("qna.csv")), "Q"))
    assert a == b and len(a) == 8


def test_rows_short_line_raises():
    text = _read("cli.csv") + "OECD.SDD.STES:DSD_STES@DF_CLI(4.1),USA,M\n"
    with pytest.raises(ValueError, match="line 9"):
        list(sdmx.rows(io.StringIO(text), "S1"))


def test_indicator_codes():
    codes = sdmx.indicator_codes(io.StringIO(_read("cli.csv")), "S1")
    assert codes == {"S1|LI": 6, "S1|BCICP": 1}


def test_csv_errors_become_value_errors():
    header = _read("cli.csv").splitlines()[0]
    text = header + "\n" + '"' + "x" * 200_000 + '"\n'
    with pytest.raises(ValueError):
        list(sdmx.rows(io.StringIO(text), "S1"))
    with pytest.raises(ValueError):
        sdmx.indicator_codes(io.StringIO(text), "S1")
