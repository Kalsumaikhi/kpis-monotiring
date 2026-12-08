import json
import zipfile
from pathlib import Path

import httpx
import openpyxl
import pytest
import respx

from app.connectors.registry import CONNECTORS
from app.connectors.undp_hdr import DOWNLOADS_URL, UndpHdr

FX = Path(__file__).parent / "fixtures" / "undp_hdr"
CSV_URL = "https://hdr.undp.org/sites/default/files/2025_HDR/HDR25_Composite_indices_complete_time_series.csv"
MPI_URL = ("https://hdr.undp.org/sites/default/files/publications/additional-files/2026-10/"
           "2026_gMPI_Table1and2.xlsx")
SOURCES = {"composite": "HDR25_Composite_indices_complete_time_series.csv",
           "mpi": "2026_gMPI_Table1and2.xlsx"}


def _raw(tmp_path, composite: bytes | None = None, mpi: bytes | None = None,
         sources: dict | None = None, skip=()) -> Path:
    p = tmp_path / "raw.zip"
    with zipfile.ZipFile(p, "w") as z:
        if "composite.csv" not in skip:
            z.writestr("composite.csv", composite if composite is not None
                       else (FX / "composite.csv").read_bytes())
        if "mpi.xlsx" not in skip:
            z.writestr("mpi.xlsx", mpi if mpi is not None else (FX / "mpi.xlsx").read_bytes())
        z.writestr("sources.json", json.dumps(sources if sources is not None else SOURCES))
    return p


def _get(rows, indicator, country, period):
    hit = [r for r in rows if (r.indicator, r.country, r.period) == (indicator, country, period)]
    assert len(hit) <= 1
    return hit[0] if hit else None


def test_registered():
    c = CONNECTORS["undp-hdr"]
    assert c.area == "social" and c.raw_suffix == ".zip"
    assert not getattr(c, "requires_key", False)
    assert "UNDP" in c.attribution and "CC BY 3.0 IGO" in c.attribution


def test_parse_composite(tmp_path):
    res = UndpHdr().parse(_raw(tmp_path))
    rows = list(res.rows)
    assert res.complete is True and res.warnings == []
    assert _get(rows, "hdi", "AFG", "2023").value == "0.496"
    assert _get(rows, "hdi", "AFG", "1990").value == "0.285"
    assert _get(rows, "hdi", "AGO", "1990") is None  # empty cell: no row
    assert _get(rows, "hdi_rank", "AFG", "latest").value == "181"
    assert _get(rows, "gii", "NOR", "2023") is not None
    assert _get(rows, "hdi", "ZZK.WORLD", "2023").value == "0.756"  # aggregates kept
    assert _get(rows, "hdi", "CIV", "2023").value == "0.582"
    assert {r.dataset for r in rows} == {"HDR", "HDR-MPI"}
    hdr = [r for r in rows if r.dataset == "HDR"]
    assert all((len(r.period) == 4 and r.period.isdigit()) or r.period == "latest" for r in hdr)
    names = {i.code: i.name for i in res.indicators}
    assert names["hdi"] == "Human Development Index (value)"
    assert names["gdi"] == "Gender Development Index (value)"
    assert names["mpi_value"] == "Multidimensional Poverty Index (value)"
    assert res.vintage == "HDR25 composite indices"  # the composite edition only (M2)
    codes = [i.code for i in res.indicators if i.code.startswith("mpi_")]
    assert res.part_vintages == {"mpi": ("gMPI 2026", codes)} and len(codes) == 9


def test_parse_mpi(tmp_path):
    rows = [r for r in UndpHdr().parse(_raw(tmp_path)).rows if r.dataset == "HDR-MPI"]
    assert _get(rows, "mpi_value", "AFG", "2022/2023").value == pytest.approx(0.3603053)
    assert _get(rows, "mpi_headcount", "AFG", "2022/2023").value == pytest.approx(64.88285)
    assert _get(rows, "mpi_intensity", "AFG", "2022/2023") is not None
    assert _get(rows, "mpi_severe", "AGO", "2023/2024") is not None
    assert _get(rows, "mpi_vulnerable", "AGO", "2023/2024") is not None
    assert _get(rows, "mpi_contrib_health", "AGO", "2023/2024") is not None
    assert _get(rows, "mpi_contrib_education", "AGO", "2023/2024") is not None
    assert _get(rows, "mpi_contrib_living", "AGO", "2023/2024") is not None
    assert _get(rows, "mpi_value", "NRU", "2023") is not None  # "Naoero" in the MPI table
    assert _get(rows, "mpi_value", "ALB", "2017/2018") is not None  # the 2014-2019 block
    assert _get(rows, "mpi_inequality", "ARG", "2019/2020") is None  # ".." is no value
    assert {r.country for r in rows} == {"AFG", "AGO", "ARG", "NRU", "ALB", "DZA"}


def test_parse_is_deterministic(tmp_path):
    raw = _raw(tmp_path)
    a, b = list(UndpHdr().parse(raw).rows), list(UndpHdr().parse(raw).rows)
    assert a == b and len(a) > 500


@respx.mock
def test_download_discovers_links_and_parses(tmp_path):
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(
        200, text=(FX / "downloads.html").read_text(), headers={"content-type": "text/html"}))
    csv_route = respx.get(CSV_URL).mock(return_value=httpx.Response(
        200, content=(FX / "composite.csv").read_bytes()))
    respx.get(MPI_URL).mock(return_value=httpx.Response(200, content=(FX / "mpi.xlsx").read_bytes()))
    dest = tmp_path / "raw.zip"
    with httpx.Client() as client:
        UndpHdr().download(client, dest)
    assert csv_route.calls[0].request.headers["user-agent"] == "KPI-Monitor/1.0"
    with zipfile.ZipFile(dest) as z:
        assert sorted(z.namelist()) == ["composite.csv", "mpi.xlsx", "sources.json"]
        assert json.loads(z.read("sources.json")) == SOURCES
    res = UndpHdr().parse(dest)
    assert res.complete is True and _get(list(res.rows), "hdi", "TUR", "2023") is not None


@respx.mock
def test_download_without_composite_link_fails(tmp_path):
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(200, text="<html>moved</html>"))
    with pytest.raises(ValueError, match="no link to the composite indices CSV"):
        with httpx.Client() as client:
            UndpHdr().download(client, tmp_path / "raw.zip")


@respx.mock
def test_download_refuses_a_link_off_the_hdr_site(tmp_path):
    page = '<a href="https://evil.example.com/HDR25_Composite_indices_complete_time_series.csv">x</a>'
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(200, text=page))
    with pytest.raises(ValueError, match="no link to the composite indices CSV"):
        with httpx.Client() as client:
            UndpHdr().download(client, tmp_path / "raw.zip")


@respx.mock
def test_download_http_error_fails(tmp_path):
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(
        200, text=(FX / "downloads.html").read_text()))
    respx.get(CSV_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(RuntimeError, match=r"^HDR download failed \(HTTP 503\)$"):
        with httpx.Client() as client:
            UndpHdr().download(client, tmp_path / "raw.zip")


@respx.mock
def test_download_without_mpi_link_still_downloads(tmp_path):
    page = f'<a href="{CSV_URL}">csv</a>'
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(200, text=page))
    respx.get(CSV_URL).mock(return_value=httpx.Response(200, content=(FX / "composite.csv").read_bytes()))
    dest = tmp_path / "raw.zip"
    with httpx.Client() as client:
        UndpHdr().download(client, dest)
    res = UndpHdr().parse(dest)
    assert res.complete is False
    assert res.warnings == ["incomplete: MPI table not found on the HDR downloads page, "
                            "MPI rows kept as they are"]
    assert res.part_vintages == {}
    assert {r.dataset for r in res.rows} == {"HDR"}


def test_html_instead_of_csv_is_a_clear_error(tmp_path):
    html = b"<!DOCTYPE html><html><head><title>Page not found</title></head></html>"
    with pytest.raises(ValueError, match="HDR composite file is HTML, not CSV"):
        UndpHdr().parse(_raw(tmp_path, composite=html))


def test_renamed_id_column_is_a_clear_error(tmp_path):
    data = (FX / "composite.csv").read_bytes().replace(b"iso3,", b"ISO_code,", 1)
    with pytest.raises(ValueError, match="HDR composite CSV lacks columns"):
        UndpHdr().parse(_raw(tmp_path, composite=data))


def test_no_year_columns_is_a_clear_error(tmp_path):
    data = b"iso3,country\r\nAFG,Afghanistan\r\nZZK.WORLD,World\r\n"
    with pytest.raises(ValueError, match="no year columns"):
        UndpHdr().parse(_raw(tmp_path, composite=data))


def test_truncated_composite_is_a_clear_error(tmp_path):
    lines = (FX / "composite.csv").read_bytes().split(b"\r\n")
    data = b"\r\n".join(lines[:4]) + b"\r\n"
    with pytest.raises(ValueError, match="no World row"):
        UndpHdr().parse(_raw(tmp_path, composite=data))


def test_missing_member_is_a_clear_error(tmp_path):
    with pytest.raises(ValueError, match="lacks composite.csv"):
        UndpHdr().parse(_raw(tmp_path, skip=("composite.csv",)))


def test_changed_mpi_layout_is_incomplete_not_removed(tmp_path):
    wb = openpyxl.load_workbook(FX / "mpi.xlsx")
    wb.worksheets[0].cell(row=6, column=12).value = "Something else"  # "Intensity of deprivation"
    p = tmp_path / "mpi.xlsx"
    wb.save(p)
    res = UndpHdr().parse(_raw(tmp_path, mpi=p.read_bytes()))
    assert res.complete is False
    assert res.warnings[0].startswith("incomplete: MPI table layout changed")
    assert {r.dataset for r in res.rows} == {"HDR"}


def test_mpi_member_that_is_not_a_workbook_is_incomplete(tmp_path):
    res = UndpHdr().parse(_raw(tmp_path, mpi=b"<html>error</html>"))
    assert res.complete is False
    assert res.warnings[0] == ("incomplete: MPI table could not be read (not an xlsx workbook), "
                               "MPI rows kept as they are")


def test_unmatched_mpi_country_keeps_the_name_and_warns(tmp_path):
    data = (FX / "composite.csv").read_bytes()
    data = b"\r\n".join(l for l in data.split(b"\r\n") if not l.startswith(b"DZA,"))
    res = UndpHdr().parse(_raw(tmp_path, composite=data))
    rows = [r for r in res.rows if r.dataset == "HDR-MPI"]
    assert _get(rows, "mpi_value", "Algeria", "2018/2019") is not None
    assert "MPI countries without an ISO3 code in the HDR file: Algeria" in res.warnings


# --- final wave ---------------------------------------------------------------------------

def test_single_year_rank_and_group_indicators_use_period_latest(tmp_path):
    res = UndpHdr().parse(_raw(tmp_path))
    rows = [r for r in res.rows if r.dataset == "HDR"]
    for code in ("hdi_rank", "gdi_group", "gii_rank", "rankdiff_hdi_phdi"):
        assert {r.period for r in rows if r.indicator == code} == {"latest"}, code
    assert _get(rows, "hdi_rank", "AFG", "latest").value == "181"
    assert _get(rows, "hdi", "AFG", "2023") is not None  # time series keep their years
    desc = {i.code: i.description for i in res.indicators}
    assert "2023" in desc["hdi_rank"]


def test_new_edition_is_a_silent_baseline():
    assert UndpHdr.baseline_on_new_vintage is True


def _page(*hrefs, quote='"'):
    return "".join(f"<a href={quote}{h}{quote}>x</a>" for h in hrefs)


def test_link_regex_unescapes_accepts_quotes_and_picks_latest_edition():
    old = "https://hdr.undp.org/sites/default/files/2025_HDR/HDR25_Composite_indices_complete_time_series.csv"
    new = "/sites/default/files/2026_HDR/HDR26_Composite_indices_complete_time_series.csv?v=1&amp;x=2"
    page = _page(old) + _page(new, quote="'")
    from app.connectors.undp_hdr import _COMPOSITE_LINK, _MPI_LINK
    assert UndpHdr._link(page, _COMPOSITE_LINK) == (
        "https://hdr.undp.org/sites/default/files/2026_HDR/"
        "HDR26_Composite_indices_complete_time_series.csv?v=1&x=2")
    mpi = _page("https://hdr.undp.org/a/2026_gMPI_Table1and2.xlsx",
                "https://hdr.undp.org/b/2025_gMPI_Table1and2.xlsx", quote="'")
    assert UndpHdr._link(mpi, _MPI_LINK) == "https://hdr.undp.org/a/2026_gMPI_Table1and2.xlsx"


@respx.mock
def test_redirect_off_site_is_refused(tmp_path):
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(
        200, text=(FX / "downloads.html").read_text()))
    respx.get(CSV_URL).mock(return_value=httpx.Response(
        302, headers={"location": "https://evil.example.com/x.csv"}))
    evil = respx.get("https://evil.example.com/x.csv").mock(return_value=httpx.Response(200))
    with pytest.raises(RuntimeError, match="HDR redirect off site refused"):
        with httpx.Client(follow_redirects=True) as client:
            UndpHdr().download(client, tmp_path / "raw.zip")
    assert not evil.called


@respx.mock
def test_redirect_on_site_is_followed(tmp_path):
    moved = "https://hdr.undp.org/data-center/downloads-moved"
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(301, headers={"location": moved}))
    respx.get(moved).mock(return_value=httpx.Response(
        200, text=(FX / "downloads.html").read_text()))
    respx.get(CSV_URL).mock(return_value=httpx.Response(
        200, content=(FX / "composite.csv").read_bytes()))
    respx.get(MPI_URL).mock(return_value=httpx.Response(200, content=(FX / "mpi.xlsx").read_bytes()))
    dest = tmp_path / "raw.zip"
    with httpx.Client(follow_redirects=True) as client:
        UndpHdr().download(client, dest)
    assert UndpHdr().parse(dest).complete is True


@respx.mock
def test_mpi_404_is_incomplete_not_failed(tmp_path):
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(
        200, text=(FX / "downloads.html").read_text()))
    respx.get(CSV_URL).mock(return_value=httpx.Response(
        200, content=(FX / "composite.csv").read_bytes()))
    respx.get(MPI_URL).mock(return_value=httpx.Response(404))
    dest = tmp_path / "raw.zip"
    with httpx.Client() as client:
        UndpHdr().download(client, dest)
    res = UndpHdr().parse(dest)
    assert res.complete is False
    assert res.warnings == ["incomplete: MPI table download failed (HTTP 404), "
                            "MPI rows kept as they are"]
    assert {r.dataset for r in res.rows} == {"HDR"}
    assert res.vintage == "HDR25 composite indices"  # stable: no false new release
    assert res.part_vintages == {}  # no MPI rows: the stored MPI edition is kept


@respx.mock
def test_download_size_cap(tmp_path, monkeypatch):
    from app.connectors import undp_hdr

    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(
        200, text=(FX / "downloads.html").read_text()))
    respx.get(CSV_URL).mock(return_value=httpx.Response(
        200, content=(FX / "composite.csv").read_bytes()))
    monkeypatch.setattr(undp_hdr, "MAX_FILE", 1000)
    with pytest.raises(RuntimeError, match=r"^HDR download is larger than"):
        with httpx.Client() as client:
            UndpHdr().download(client, tmp_path / "raw.zip")
    assert not (tmp_path / "raw.zip").exists()


# --- review wave: incomplete prefix, vintage, MPI edition tracked apart (I1, I2, M1, M2) ----

def test_vintage_never_contains_the_marker_separator(tmp_path):
    res = UndpHdr().parse(_raw(tmp_path))
    assert "; " not in res.vintage


CSV26_URL = CSV_URL.replace("2025_HDR/HDR25", "2026_HDR/HDR26")
MPI25_URL = MPI_URL.replace("2026_gMPI", "2025_gMPI")


def _mpi_bytes(factor: float = 1.0) -> bytes:
    import io
    wb = openpyxl.load_workbook(FX / "mpi.xlsx")
    ws = wb.worksheets[0]
    for row in ws.iter_rows():
        for c in row:
            if c.column > 3 and isinstance(c.value, float):
                c.value = c.value * factor
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _serve(composite=CSV_URL, mpi=MPI_URL, mpi_response=None, csv=None):
    page = (FX / "downloads.html").read_text().replace(CSV_URL, composite).replace(MPI_URL, mpi)
    respx.get(DOWNLOADS_URL).mock(return_value=httpx.Response(200, text=page))
    respx.get(composite).mock(return_value=httpx.Response(
        200, content=csv if csv is not None else (FX / "composite.csv").read_bytes()))
    respx.get(mpi).mock(return_value=mpi_response or httpx.Response(200, content=_mpi_bytes()))


@pytest.fixture
def hdr(db_session, session_factory):
    from app.models import Source
    db_session.add(Source(slug="undp-hdr", name="UNDP HDR", area="social", access="url"))
    db_session.flush()
    return session_factory


def _mpi_changes(db_session):
    from sqlalchemy import func, select
    from app.models import Change
    return db_session.scalar(select(func.count()).select_from(Change)
                             .where(Change.dataset == "HDR-MPI"))


@respx.mock
def test_pipeline_mpi_404_in_a_release_then_recovery(hdr, db_session):
    from app.core import pipeline
    _serve()
    assert pipeline.run_source(hdr, "undp-hdr").status == "baseline"
    # a new composite edition while the MPI file answers 404
    respx.reset()
    _serve(composite=CSV26_URL, mpi_response=httpx.Response(404))
    run = pipeline.run_source(hdr, "undp-hdr")
    assert run.status == "baseline" and run.removed == 0
    assert "new release HDR26 composite indices" in run.error
    assert pipeline.is_incomplete(run.error)
    # recovery: same MPI edition, same values: nothing to report
    respx.reset()
    _serve(composite=CSV26_URL)
    run = pipeline.run_source(hdr, "undp-hdr")
    assert run.status == "no_change" and _mpi_changes(db_session) == 0, run.error
    # a real MPI change within the same edition still alerts
    respx.reset()
    _serve(composite=CSV26_URL, mpi_response=httpx.Response(200, content=_mpi_bytes(1.5)))
    run = pipeline.run_source(hdr, "undp-hdr")
    assert run.status in ("ok", "suspect_pending") and run.altered > 0


@respx.mock
def test_pipeline_new_mpi_edition_is_a_silent_baseline_for_mpi_only(hdr, db_session):
    from app.core import pipeline
    _serve(mpi=MPI25_URL)
    pipeline.run_source(hdr, "undp-hdr")
    respx.reset()
    _serve(mpi=MPI_URL, mpi_response=httpx.Response(200, content=_mpi_bytes(1.5)))
    run = pipeline.run_source(hdr, "undp-hdr")
    assert run.status == "no_change" and run.altered == 0, run.error
    assert _mpi_changes(db_session) == 0
    assert run.error is None  # not a composite release


@respx.mock
def test_pipeline_mpi_first_seen_after_a_run_without_mpi_rows_is_silent(hdr, db_session):
    from app.core import pipeline
    _serve(mpi_response=httpx.Response(404))
    pipeline.run_source(hdr, "undp-hdr")
    respx.reset()
    _serve()
    run = pipeline.run_source(hdr, "undp-hdr")
    assert run.status == "no_change" and run.added == 0, run.error
    assert _mpi_changes(db_session) == 0
