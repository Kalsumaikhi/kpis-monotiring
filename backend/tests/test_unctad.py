import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from app.connectors import curated
from app.connectors.registry import CONNECTORS
from app.connectors.unctad import API, Unctad
from tests.sevenzip_util import make_7z

FX = Path(__file__).parent / "fixtures" / "unctad"
GDP, TRADE, LSCI = "US.GDPTotal", "US.TradeMerchTotal", "US.LSCI"


def _conn() -> Unctad:
    c = Unctad()
    c.delay = 0
    return c


def _mock(report: str, csv_name: str | None = None, *, blob: bytes | None = None,
          files: list | None = None, title: str = "A title") -> None:
    base = report.replace(".", "_")
    if files is None:
        files = [{"fileId": 1, "fileName": "From 1970 to 2025", "fileBlobName": base,
                  "fileSize": 100}]
    respx.get(f"{API}/api/reportMetadata/{report}/bulkDownloadFiles").mock(
        return_value=httpx.Response(200, json=files))
    respx.get(f"{API}/api/reportMetadata/{report}/titleAndPublicationDate").mock(
        return_value=httpx.Response(200, json={"title": title,
                                               "publicationDate": "2026-06-26T12:34:00"}))
    if blob is None and csv_name:
        blob = make_7z(f"{base}.csv", (FX / csv_name).read_bytes())
    if blob is not None:
        respx.get(f"{API}/bulkdownload/{report}/{base}").mock(
            return_value=httpx.Response(200, content=blob))


def _run(tmp_path: Path, series: list[str]):
    raw = tmp_path / "raw.zip"
    with httpx.Client() as client:
        _conn().download(client, raw, series=series)
    return raw, _conn().parse(raw)


def _get(rows, indicator, country, period, **dims):
    hit = [r for r in rows if (r.indicator, r.country, r.period) == (indicator, country, period)
           and all(dict(r.dims).get(k) == v for k, v in dims.items())]
    assert len(hit) <= 1
    return hit[0].value if hit else None


def test_registered_and_defaults():
    c = CONNECTORS["unctad"]
    assert (c.raw_suffix, c.area, c.access) == (".zip", "economic", "url")
    assert "UNCTAD" in c.attribution
    assert curated.supports_series(c)
    assert 15 <= len(c.DEFAULT_SERIES) <= 25
    assert curated.validate_series(list(c.DEFAULT_SERIES)) == list(c.DEFAULT_SERIES)


@respx.mock
def test_download_and_parse(tmp_path):
    _mock(GDP, "gdp.csv", title="Gross domestic product: Total and per capita - Annual")
    _mock(TRADE, "trade.csv")
    raw, res = _run(tmp_path, [GDP, TRADE])
    assert res.complete is True and res.warnings == []
    rows = list(res.rows)
    assert {r.dataset for r in rows} == {GDP, TRADE}
    cur = f"{GDP}|Millions of US$ at current prices"
    # M49 -> ISO3 for countries (Taiwan 158 -> TWN); aggregates and former states keep the code
    assert _get(rows, cur, "DEU", "2024") == "4659929.337"
    assert _get(rows, cur, "TWN", "2024") == "797003.779"
    assert _get(rows, cur, "0000", "2024") == "111565144.065"
    assert _get(rows, cur, "810", "1990") == "790484.357"
    assert _get(rows, cur, "810", "2024") is None  # "Not applicable": no value, no row
    assert _get(rows, f"{GDP}|Real growth rate", "DEU", "2024") == "-0.23853"
    # a dimension column (with a Label column) goes into dims as its code
    tv = f"{TRADE}|Millions of US$ at current prices"
    assert _get(rows, tv, "DEU", "2024", Flow="02") == "1676408.1"
    assert _get(rows, tv, "DEU", "2024", Flow="01") == "1414152.7"
    assert all(set(dict(r.dims)) == {"Flow"} for r in rows if r.dataset == TRADE)
    assert all(dict(r.dims) == {} for r in rows if r.dataset == GDP)
    # 4 GDP economies x 6 measures - 6 empty + 4 trade rows x 3 measures
    assert len(rows) == 5 * 6 - 6 + 4 * 3
    metas = {m.code: m for m in res.indicators}
    assert len(metas) == 9
    assert metas[cur].unit == "Millions of US$ at current prices"
    assert metas[cur].name.startswith("Gross domestic product: Total and per capita")
    # deterministic, and driven by the raw file alone
    assert list(_conn().parse(raw).rows) == rows
    with zipfile.ZipFile(raw) as z:
        assert json.loads(z.read("manifest.json"))["series"] == [GDP, TRADE]


@respx.mock
def test_quarter_period_and_label_columns(tmp_path):
    _mock(LSCI, "lsci.csv")
    _mock(GDP, "gdp.csv")
    _raw, res = _run(tmp_path, [LSCI, GDP])
    rows = [r for r in res.rows if r.dataset == LSCI]
    assert len(rows) == 16
    assert _get(rows, f"{LSCI}|Index (average Q1 2023 = 100)", "CHN", "2025Q02") == "1291.28383"
    assert all(dict(r.dims) == {} for r in rows)  # "Quarter Label" is not a dimension


@respx.mock
def test_unknown_report_is_a_series_failure(tmp_path):
    _mock(GDP, "gdp.csv")
    _mock("US.Nope", files=[])
    _raw, res = _run(tmp_path, [GDP, "US.Nope"])
    assert res.complete is False
    assert res.warnings[0].startswith("incomplete: 1 of 2 series failed: US.Nope (unknown id)")
    assert {r.dataset for r in res.rows} == {GDP}


@respx.mock
def test_html_with_status_200_is_a_series_failure(tmp_path):
    _mock(GDP, "gdp.csv")
    _mock(TRADE, blob=b"<!DOCTYPE html><html><body>maintenance</body></html>")
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert res.complete is False
    assert f"{TRADE} (not a 7z file" in res.warnings[0]


@respx.mock
def test_http_errors_and_bad_metadata(tmp_path):
    _mock(GDP, "gdp.csv")
    respx.get(f"{API}/api/reportMetadata/US.A/bulkDownloadFiles").mock(
        return_value=httpx.Response(503))
    respx.get(f"{API}/api/reportMetadata/US.B/bulkDownloadFiles").mock(
        return_value=httpx.Response(200, text="<html>oops</html>"))
    _mock("US.C", files=[{"fileBlobName": "../../etc/passwd"}])
    respx.get(f"{API}/api/reportMetadata/US.D/bulkDownloadFiles").mock(
        side_effect=httpx.ConnectError("secret detail"))
    _raw, res = _run(tmp_path, [GDP, "US.A", "US.B", "US.C", "US.D", "bad id/.."])
    w = res.warnings[0]
    assert w.startswith("incomplete: 5 of 6 series failed")
    for part in ("US.A (HTTP 503)", "US.B (unexpected metadata)", "US.C (unexpected metadata)",
                 "US.D (ConnectError)", "bad id/.. (malformed id)"):
        assert part in w
    assert "secret" not in w


@respx.mock
def test_report_without_economy_column_fails(tmp_path):
    _mock(GDP, "gdp.csv")
    bilateral = b"Year,FlagOfRegistration,FlagOfRegistration Label,Ships,Ships Footnote\n" \
                b"2024,276,Germany,5,\n"
    _mock("US.Fleet", blob=make_7z("x.csv", bilateral))
    _raw, res = _run(tmp_path, [GDP, "US.Fleet"])
    assert "US.Fleet (no Economy column" in res.warnings[0]


@respx.mock
def test_empty_report_fails(tmp_path):
    _mock(GDP, "gdp.csv")
    header = (FX / "gdp.csv").read_bytes().splitlines(keepends=True)[0]
    _mock(TRADE, blob=make_7z("x.csv", header))
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert f"{TRADE} (no observations)" in res.warnings[0]


@respx.mock
def test_all_series_failed_fails_the_run(tmp_path):
    _mock("US.Nope", files=[])
    raw = tmp_path / "raw.zip"
    with httpx.Client() as client:
        _conn().download(client, raw, series=["US.Nope"])
    with pytest.raises(curated.AllSeriesFailed):
        _conn().parse(raw)


@respx.mock
def test_several_bulk_files_per_report(tmp_path):
    files = [{"fileBlobName": "US_GDPTotal_1"}, {"fileBlobName": "US_GDPTotal_2"}]
    _mock(GDP, files=files)
    lines = (FX / "gdp.csv").read_bytes().splitlines(keepends=True)
    respx.get(f"{API}/bulkdownload/{GDP}/US_GDPTotal_1").mock(return_value=httpx.Response(
        200, content=make_7z("a.csv", b"".join(lines[:3]))))
    respx.get(f"{API}/bulkdownload/{GDP}/US_GDPTotal_2").mock(return_value=httpx.Response(
        200, content=make_7z("b.csv", lines[0] + b"".join(lines[3:]))))
    _raw, res = _run(tmp_path, [GDP])
    assert res.complete is True
    assert len(list(res.rows)) == 5 * 6 - 6


# --- review round 1 ---------------------------------------------------------------------------

@respx.mock
def test_corrupt_7z_member_is_a_series_failure(tmp_path):
    _mock(GDP, "gdp.csv")
    bad = bytearray(make_7z("x.csv", (FX / "trade.csv").read_bytes()))
    bad[40] ^= 0xFF  # inside the packed stream: liblzma fails while decoding
    _mock(TRADE, blob=bytes(bad))
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert res.complete is False
    assert f"{TRADE} (7z: " in res.warnings[0]
    assert {r.dataset for r in res.rows} == {GDP}


@respx.mock
def test_csv_error_is_a_series_failure(tmp_path):
    _mock(GDP, "gdp.csv")
    text = (FX / "trade.csv").read_bytes().replace(b"\n", b"\n\"" + b"y" * 200_000 + b"\"\n", 1)
    _mock(TRADE, blob=make_7z("x.csv", text))
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert res.complete is False and res.warnings[0].startswith("incomplete: 1 of 2")
    assert {r.dataset for r in res.rows} == {GDP}


@respx.mock
def test_unclassified_column_is_a_series_failure(tmp_path):
    _mock(GDP, "gdp.csv")
    text = b"Year,Economy,Economy Label,Notes,V,V Footnote\n2024,276,Germany,x,1.5,\n"
    _mock(TRADE, blob=make_7z("x.csv", text))
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert f"{TRADE} (unexpected column 'Notes')" in res.warnings[0]


@respx.mock
def test_rate_limited_bulk_file_is_a_series_failure(tmp_path):
    _mock(GDP, "gdp.csv")
    _mock(TRADE)
    respx.get(f"{API}/bulkdownload/{TRADE}/US_TradeMerchTotal").mock(
        return_value=httpx.Response(429))
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert f"{TRADE} (HTTP 429)" in res.warnings[0]


@respx.mock
def test_unpacked_size_cap(tmp_path, monkeypatch):
    from app.connectors import unctad

    _mock(GDP, "gdp.csv")
    _mock(TRADE, "trade.csv")
    monkeypatch.setattr(unctad, "MAX_UNPACKED", 1000)  # gdp.csv is 1.3 KB, trade.csv 0.6 KB
    _raw, res = _run(tmp_path, [GDP, TRADE])
    assert f"{GDP} (7z: unpacked size" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {TRADE}


@respx.mock
def test_each_member_is_decompressed_once(tmp_path, monkeypatch):
    from app.connectors import unctad

    _mock(GDP, "gdp.csv")
    _mock(TRADE, "trade.csv")
    raw = tmp_path / "raw.zip"
    with httpx.Client() as client:
        _conn().download(client, raw, series=[GDP, TRADE])
    calls = []
    real = unctad.extract_single

    def counting(*a, **kw):
        calls.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(unctad, "extract_single", counting)
    res = _conn().parse(raw)
    assert len(list(res.rows)) == 24 + 12
    assert len(calls) == 2


@pytest.fixture
def piped(db_session, session_factory, monkeypatch):
    from app.connectors import registry
    from app.models import Source

    src = Source(slug="unctad", name="UNCTAD", area="economic", access="url",
                 config={"series": [GDP, TRADE]})
    db_session.add(src)
    db_session.flush()
    monkeypatch.setitem(registry.CONNECTORS, "unctad", _conn())
    return src, session_factory


@respx.mock
def test_pipeline_failed_series_kept_other_removals_held(piped, db_session):
    """Removals are scoped per failed series (review M4): the failed series' rows are left
    alone; the other series' big shrink is held for review by the removal guard."""
    from sqlalchemy import func, select

    from app.core import pipeline
    from app.models import DataPoint

    src, sf = piped
    _mock(GDP, "gdp.csv")
    _mock(TRADE, "trade.csv")
    run = pipeline.run_source(sf, "unctad")
    assert run.status == "baseline", run.error
    count = select(func.count()).select_from(DataPoint).where(DataPoint.source_id == src.id)
    assert db_session.scalar(count) == 36
    # next check: GDP shrinks to one economy, TRADE fails -> incomplete, nothing removed
    lines = (FX / "gdp.csv").read_bytes().splitlines(keepends=True)
    _mock(GDP, blob=make_7z("g.csv", b"".join(lines[:2])))
    respx.get(f"{API}/bulkdownload/{TRADE}/US_TradeMerchTotal").mock(
        return_value=httpx.Response(503))
    run = pipeline.run_source(sf, "unctad")
    assert run.status != "failed", run.error
    assert "incomplete: 1 of 2 series failed" in (run.error or "")
    assert run.status == "suspect_pending" and run.removed > 0
    from app.models import PendingChange
    held = set(db_session.scalars(select(PendingChange.dataset).where(
        PendingChange.run_id == run.id, PendingChange.change_type == "removed")))
    assert held and TRADE not in held
    assert db_session.scalar(count) == 36


# --- review wave: 429 stops the run's later reports; download size cap -----------------------

@respx.mock
def test_rate_limit_stops_the_remaining_reports(tmp_path):
    _mock(GDP)
    respx.get(f"{API}/bulkdownload/{GDP}/US_GDPTotal").mock(return_value=httpx.Response(429))
    trade = respx.get(f"{API}/api/reportMetadata/{TRADE}/bulkDownloadFiles").mock(
        return_value=httpx.Response(200, json=[]))
    _mock(LSCI, "gdp.csv")
    with pytest.raises(curated.AllSeriesFailed):
        _run(tmp_path, [GDP, TRADE, LSCI])
    assert not trade.called


@respx.mock
def test_rate_limit_marks_later_reports_skipped(tmp_path):
    _mock(GDP, "gdp.csv")
    _mock(TRADE)
    respx.get(f"{API}/bulkdownload/{TRADE}/US_TradeMerchTotal").mock(
        return_value=httpx.Response(429))
    lsci = respx.get(f"{API}/api/reportMetadata/{LSCI}/bulkDownloadFiles").mock(
        return_value=httpx.Response(200, json=[]))
    _raw, res = _run(tmp_path, [GDP, TRADE, LSCI])
    assert not lsci.called
    assert f"{TRADE} (HTTP 429)" in res.warnings[0]
    assert f"{LSCI} (rate limited (skipped))" in res.warnings[0]


@respx.mock
def test_download_size_cap(tmp_path, monkeypatch):
    from app.connectors import unctad

    _mock(GDP, "gdp.csv")
    _mock(TRADE, "trade.csv")
    monkeypatch.setattr(unctad, "MAX_DOWNLOAD", 300)
    with pytest.raises(curated.AllSeriesFailed, match="download larger than"):
        _run(tmp_path, [GDP, TRADE])
