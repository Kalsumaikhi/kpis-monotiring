import io
import json
import zipfile
from pathlib import Path

import httpx
import openpyxl
import pytest
import respx

from app.connectors.registry import CONNECTORS
from app.connectors.whr import DATA_PAGE, WHR_ISO3, Whr

FX = Path(__file__).parent / "fixtures" / "whr"
FILE_URL = "https://files.worldhappiness.report/WHR26_Data_Figure_2.1.xlsx"
SOURCE = {"file": "WHR26_Data_Figure_2.1.xlsx"}


def _raw(tmp_path, figure: bytes | None = None, source: dict | None = None, skip=()) -> Path:
    p = tmp_path / "raw.zip"
    with zipfile.ZipFile(p, "w") as z:
        if "figure.xlsx" not in skip:
            z.writestr("figure.xlsx", figure if figure is not None
                       else (FX / "figure.xlsx").read_bytes())
        if "source.json" not in skip:
            z.writestr("source.json", json.dumps(source if source is not None else SOURCE))
    return p


def _edited(edit) -> bytes:
    wb = openpyxl.load_workbook(FX / "figure.xlsx")
    edit(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _get(rows, indicator, country, period):
    hit = [r for r in rows if (r.indicator, r.country, r.period) == (indicator, country, period)]
    assert len(hit) <= 1
    return hit[0] if hit else None


def test_registered():
    c = CONNECTORS["whr"]
    assert c.area == "social" and c.raw_suffix == ".zip" and c.access == "url"
    assert not getattr(c, "requires_key", False)
    assert "World Happiness Report" in c.attribution


def test_parse(tmp_path):
    res = Whr().parse(_raw(tmp_path))
    rows = list(res.rows)
    assert res.complete is True and res.warnings == []
    assert res.vintage == "WHR26 (Figure 2.1 data)"
    assert {r.dataset for r in rows} == {"WHR"}
    assert _get(rows, "life_evaluation", "FIN", "2025").value == 7.764
    assert _get(rows, "rank", "FIN", "2025").value == 1.0
    assert _get(rows, "life_evaluation_lower", "FIN", "2025").value == 7.69
    assert _get(rows, "explained_gdp", "FIN", "2025").value == 1.915
    assert _get(rows, "dystopia_residual", "FIN", "2025").value == 1.582
    # names mapped to ISO3, including renamed ones and non-ASCII names
    assert _get(rows, "life_evaluation", "CIV", "2025") is not None
    assert _get(rows, "life_evaluation", "TUR", "2025") is not None
    assert _get(rows, "life_evaluation", "XKX", "2025") is not None
    assert _get(rows, "life_evaluation", "TWN", "2025") is not None
    assert _get(rows, "life_evaluation", "SWZ", "2020") is not None  # "Swaziland"
    assert _get(rows, "life_evaluation", "SWZ", "2025") is not None  # "Eswatini"
    # no ISO3 code: name kept, no warning
    assert _get(rows, "life_evaluation", "North Cyprus", "2020") is not None
    # empty cells give no row
    assert _get(rows, "explained_freedom", "TJK", "2025") is None
    assert _get(rows, "explained_gdp", "FIN", "2018") is None
    assert _get(rows, "life_evaluation", "FIN", "2018").value == 7.769
    codes = [i.code for i in res.indicators]
    assert codes[0] == "life_evaluation" and "rank" in codes and len(codes) == 11
    assert all(r.period.isdigit() and len(r.period) == 4 for r in rows)


def test_parse_is_deterministic(tmp_path):
    a = [(r.indicator, r.country, r.period, r.value) for r in Whr().parse(_raw(tmp_path)).rows]
    b = [(r.indicator, r.country, r.period, r.value) for r in Whr().parse(_raw(tmp_path)).rows]
    assert a == b and len(a) > 100


def test_unmatched_country_kept_with_warning(tmp_path):
    def edit(wb):
        wb.worksheets[0].cell(row=2, column=3).value = "Atlantis"
    res = Whr().parse(_raw(tmp_path, _edited(edit)))
    rows = list(res.rows)
    assert res.complete is True
    assert any(r.country == "Atlantis" for r in rows)
    assert res.warnings == ["countries without an ISO3 code (kept by name): Atlantis"]


def test_renamed_column_fails(tmp_path):
    def edit(wb):
        wb.worksheets[0].cell(row=1, column=4).value = "Ladder score"
    with pytest.raises(ValueError, match=r"lacks columns: \['Life evaluation \(3-year average\)'\]"):
        Whr().parse(_raw(tmp_path, _edited(edit)))


def test_renamed_sheet_fails(tmp_path):
    def edit(wb):
        wb.worksheets[0].title = "Sheet1"
    with pytest.raises(ValueError, match="no 'Data for Figure 2.1' sheet"):
        Whr().parse(_raw(tmp_path, _edited(edit)))


def test_extra_column_warns(tmp_path):
    def edit(wb):
        wb.worksheets[0].cell(row=1, column=14).value = "Something new"
    res = Whr().parse(_raw(tmp_path, _edited(edit)))
    list(res.rows)
    assert res.warnings == ["unknown columns ignored: Something new"]


def test_html_instead_of_xlsx_fails(tmp_path):
    with pytest.raises(ValueError, match="HTML page, not an Excel workbook"):
        Whr().parse(_raw(tmp_path, b"<!DOCTYPE html><html><body>Not found</body></html>"))


def test_not_a_workbook_fails(tmp_path):
    with pytest.raises(ValueError, match="not an xlsx workbook"):
        Whr().parse(_raw(tmp_path, b"garbage bytes"))


def test_no_rows_fails(tmp_path):
    def edit(wb):
        ws = wb.worksheets[0]
        ws.delete_rows(2, ws.max_row)
    with pytest.raises(ValueError, match="no data rows"):
        Whr().parse(_raw(tmp_path, _edited(edit)))


def test_bad_year_fails(tmp_path):
    def edit(wb):
        wb.worksheets[0].cell(row=2, column=1).value = "latest"
    with pytest.raises(ValueError, match="year"):
        Whr().parse(_raw(tmp_path, _edited(edit)))


def test_duplicate_country_year_fails(tmp_path):
    def edit(wb):
        ws = wb.worksheets[0]
        ws.append([c.value for c in ws[2]])
    with pytest.raises(ValueError, match="twice"):
        Whr().parse(_raw(tmp_path, _edited(edit)))


def test_missing_member_fails(tmp_path):
    with pytest.raises(ValueError, match="lacks figure.xlsx"):
        Whr().parse(_raw(tmp_path, skip=("figure.xlsx",)))


def test_iso_map_is_clean():
    import re
    from collections import Counter

    from app.connectors.whr import NO_ISO3
    dup = {k: v for k, v in Counter(WHR_ISO3.values()).items() if v > 1}
    assert dup == {"SWZ": 2}  # only the Swaziland -> Eswatini rename
    assert all(re.fullmatch(r"[A-Z]{3}", v) for v in WHR_ISO3.values())
    assert not NO_ISO3 & WHR_ISO3.keys()


# --- download ------------------------------------------------------------------------------


@respx.mock
def test_download_discovers_latest_link(tmp_path):
    page = respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    f = respx.get(FILE_URL).respond(200, content=(FX / "figure.xlsx").read_bytes())
    dest = tmp_path / "raw.zip"
    with httpx.Client() as client:
        Whr().download(client, dest, config={})
    assert page.called and f.called
    assert f.calls[0].request.headers["user-agent"] == "KPI-Monitor/1.0"
    with zipfile.ZipFile(dest) as z:
        assert json.loads(z.read("source.json")) == SOURCE
    res = Whr().parse(dest)
    assert res.vintage == "WHR26 (Figure 2.1 data)"
    assert not list(tmp_path.glob("*.part")) and not list(tmp_path.glob("*.member"))


@respx.mock
def test_download_follows_on_site_redirect(tmp_path, monkeypatch):
    monkeypatch.setattr("app.connectors.whr.DATA_PAGE", "https://worldhappiness.report/data-sharing/")
    respx.get("https://worldhappiness.report/data-sharing/").respond(
        301, headers={"location": DATA_PAGE})
    respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    respx.get(FILE_URL).respond(302, headers={"location": "/v/WHR26_Data_Figure_2.1.xlsx"})
    respx.get("https://files.worldhappiness.report/v/WHR26_Data_Figure_2.1.xlsx").respond(
        200, content=(FX / "figure.xlsx").read_bytes())
    with httpx.Client() as client:
        Whr().download(client, tmp_path / "raw.zip", config={})
    assert Whr().parse(tmp_path / "raw.zip").complete


@respx.mock
def test_download_refuses_off_site_redirect(tmp_path):
    respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    respx.get(FILE_URL).respond(302, headers={"location": "https://evil.example/x.xlsx"})
    evil = respx.get("https://evil.example/x.xlsx").respond(200, content=b"PK")
    with httpx.Client() as client, pytest.raises(RuntimeError, match="redirect off site"):
        Whr().download(client, tmp_path / "raw.zip", config={})
    assert not evil.called
    assert not (tmp_path / "raw.zip").exists()


@respx.mock
def test_download_refuses_off_site_link(tmp_path):
    respx.get(DATA_PAGE).respond(200, text=(
        '<a href="https://evil.example/WHR27_Data_Figure_2.1.xlsx">x</a>'
        '<a href="http://files.worldhappiness.report/WHR28_Data_Figure_2.1.xlsx">x</a>'
        '<a href="https://files.worldhappiness.report.evil.example/WHR29_Data_Figure_2.1.xlsx">'
        'x</a>'))
    with httpx.Client() as client, pytest.raises(ValueError, match="no link to the Figure 2.1"):
        Whr().download(client, tmp_path / "raw.zip", config={})


@respx.mock
def test_download_latest_is_xls_fails_clearly(tmp_path):
    respx.get(DATA_PAGE).respond(200, text=(
        '<a href="https://files.worldhappiness.report/WHR24_Data_Figure_2.1.xls">x</a>'))
    with httpx.Client() as client, pytest.raises(ValueError, match=r"\.xls"):
        Whr().download(client, tmp_path / "raw.zip", config={})


@respx.mock
def test_download_http_error_has_no_url(tmp_path):
    respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    respx.get(FILE_URL).respond(503)
    with httpx.Client() as client, pytest.raises(RuntimeError) as ei:
        Whr().download(client, tmp_path / "raw.zip", config={})
    assert str(ei.value) == "WHR download failed (HTTP 503)"


@respx.mock
def test_download_transport_error_has_no_text(tmp_path):
    respx.get(DATA_PAGE).mock(side_effect=httpx.ConnectError("boom at https://x"))
    with httpx.Client() as client, pytest.raises(RuntimeError) as ei:
        Whr().download(client, tmp_path / "raw.zip", config={})
    assert str(ei.value) == "WHR request failed (ConnectError)"


@respx.mock
def test_download_uses_config_url_override(tmp_path):
    page = respx.get(DATA_PAGE).respond(200, text="")
    url = "https://files.worldhappiness.report/WHR27_Data_Figure_2.1.xlsx"
    f = respx.get(url).respond(200, content=(FX / "figure.xlsx").read_bytes())
    with httpx.Client() as client:
        Whr().download(client, tmp_path / "raw.zip", config={"url": url})
    assert f.called and not page.called
    assert Whr().parse(tmp_path / "raw.zip").vintage == "WHR27 (Figure 2.1 data)"


@pytest.mark.parametrize("bad", [
    "http://files.worldhappiness.report/a.xlsx",
    "https://evil.example/a.xlsx",
    "https://user@files.worldhappiness.report/a.xlsx",
    "https://files.worldhappiness.report:8443/a.xlsx",
    "ftp://files.worldhappiness.report/a.xlsx",
    "https://files.worldhappiness.report/" + "a" * 600,
    "https://files.worldhappiness.report/a b.xlsx",
])
def test_override_url_validated(bad):
    with pytest.raises(ValueError):
        Whr().validate_override_url(bad)


@respx.mock
def test_download_bad_config_url_fails(tmp_path):
    with httpx.Client() as client, pytest.raises(ValueError, match="https link on"):
        Whr().download(client, tmp_path / "raw.zip", config={"url": "https://evil.example/a"})


# --- API: PATCH url ------------------------------------------------------------------------


@pytest.fixture
def api(db_session, session_factory, monkeypatch):
    from app.api import deps
    from app.api.main import create_app
    from app.config import get_settings
    from tests.conftest import api_client
    monkeypatch.setattr(get_settings(), "dashboard_password", "secret")
    app = create_app()
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.get_session_factory] = lambda: session_factory
    c = api_client(app)
    c.auth = ("anyone", "secret")
    return c


def _source(db_session, slug):
    from app.models import Source
    src = Source(slug=slug, name=slug, area="social", access="url")
    db_session.add(src)
    db_session.flush()
    return src


def test_patch_url(db_session, api):
    src = _source(db_session, "whr")
    src.config = {"other": 1}
    db_session.flush()
    url = "https://files.worldhappiness.report/WHR27_Data_Figure_2.1.xlsx"
    by = {s["slug"]: s for s in api.get("/api/sources").json()}
    assert by["whr"]["url"] is None and by["whr"]["url_supported"] is True
    r = api.patch("/api/sources/whr", json={"url": url})
    assert r.status_code == 200 and r.json()["url"] == url
    db_session.refresh(src)
    assert src.config == {"other": 1, "url": url}
    by = {s["slug"]: s for s in api.get("/api/sources").json()}
    assert by["whr"]["url"] == url
    r = api.patch("/api/sources/whr", json={"url": None})
    assert r.status_code == 200 and r.json()["url"] is None
    db_session.refresh(src)
    assert src.config == {"other": 1}


def test_patch_url_validated(db_session, api):
    _source(db_session, "whr")
    r = api.patch("/api/sources/whr", json={"url": "https://evil.example/a.xlsx"})
    assert r.status_code == 422


def test_patch_url_rejected_for_other_sources(db_session, api):
    _source(db_session, "undp-hdr")
    r = api.patch("/api/sources/undp-hdr", json={"url": "https://hdr.undp.org/a.csv"})
    assert r.status_code == 422
    by = {s["slug"]: s for s in api.get("/api/sources").json()}
    assert by["undp-hdr"]["url_supported"] is False and by["undp-hdr"]["url"] is None


def test_patch_url_409_while_running(db_session, api, held_lock):
    src = _source(db_session, "whr")
    db_session.commit()
    held_lock(src.id)
    r = api.patch("/api/sources/whr",
                  json={"url": "https://files.worldhappiness.report/WHR27_Data_Figure_2.1.xlsx"})
    assert r.status_code == 409


# --- fix round 1 ---------------------------------------------------------------------------


def test_patch_url_sets_baseline_and_clears(db_session, api):
    src = _source(db_session, "whr")
    assert not src.needs_baseline
    url = "https://files.worldhappiness.report/WHR27_Data_Figure_2.1.xlsx"
    assert api.patch("/api/sources/whr", json={"url": url}).status_code == 200
    db_session.refresh(src)
    assert src.config == {"url": url}
    assert src.needs_baseline is True and src.needs_baseline_at is not None
    src.needs_baseline = False
    src.needs_baseline_at = None
    db_session.flush()
    # the same link again changes nothing
    assert api.patch("/api/sources/whr", json={"url": url}).status_code == 200
    db_session.refresh(src)
    assert src.needs_baseline is False
    # null clears the override and is a change too
    r = api.patch("/api/sources/whr", json={"url": None})
    assert r.status_code == 200 and r.json()["url"] is None
    db_session.refresh(src)
    assert "url" not in (src.config or {})
    assert src.needs_baseline is True and src.needs_baseline_at is not None


def test_patch_url_supersedes_held_run(db_session, api):
    from app.models import Run
    src = _source(db_session, "whr")
    held = Run(source_id=src.id, status="suspect_pending", trigger="schedule")
    db_session.add(held)
    db_session.flush()
    url = "https://files.worldhappiness.report/WHR27_Data_Figure_2.1.xlsx"
    assert api.patch("/api/sources/whr", json={"url": url}).status_code == 200
    db_session.refresh(held)
    assert held.status == "superseded"
    assert held.error == "superseded by a change to the download link"


@respx.mock
def test_download_too_large_aborts(tmp_path, monkeypatch):
    monkeypatch.setattr("app.connectors.whr.MAX_FILE", 1000)
    respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    respx.get(FILE_URL).respond(200, content=(FX / "figure.xlsx").read_bytes())
    with httpx.Client() as client, pytest.raises(RuntimeError, match="larger than"):
        Whr().download(client, tmp_path / "raw.zip", config={})
    assert list(tmp_path.iterdir()) == []


@respx.mock
def test_page_too_large_aborts(tmp_path, monkeypatch):
    monkeypatch.setattr("app.connectors.whr.MAX_PAGE", 100)
    respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    with httpx.Client() as client, pytest.raises(RuntimeError, match="larger than"):
        Whr().download(client, tmp_path / "raw.zip", config={})


def test_parse_bounds_member_size(tmp_path, monkeypatch):
    monkeypatch.setattr("app.connectors.whr.MAX_FILE", 1000)
    with pytest.raises(ValueError, match="larger than"):
        Whr().parse(_raw(tmp_path))


@pytest.mark.parametrize("bad", ["7.5", "n/a", True, False])
def test_value_must_be_a_number(tmp_path, bad):
    def edit(wb):
        wb.worksheets[0].cell(row=2, column=7).value = bad  # Explained by: Log GDP per capita
    with pytest.raises(ValueError, match="'Explained by: Log GDP per capita'.*not a number"):
        Whr().parse(_raw(tmp_path, _edited(edit)))


def test_blank_string_value_is_missing(tmp_path):
    def edit(wb):
        wb.worksheets[0].cell(row=2, column=7).value = "  "
    res = Whr().parse(_raw(tmp_path, _edited(edit)))
    assert len(list(res.rows)) == len(list(Whr().parse(_raw(tmp_path)).rows)) - 1


@pytest.mark.parametrize("bad", [
    "https://files.worldhappiness.report/a\x01b.xlsx",
    "https://files.worldhappiness.report/\u00e9.xlsx",
    "https://files.worldhappiness.report/a\tb.xlsx",
])
def test_on_site_rejects_non_printable(bad):
    from app.connectors.whr import _on_site
    assert _on_site(bad) is False


def test_send_turns_invalid_url_into_clean_error(monkeypatch):
    from app.connectors import whr

    def boom(*a, **k):
        raise httpx.InvalidURL("bad url https://secret")
    with httpx.Client() as client:
        monkeypatch.setattr(client, "build_request", boom)
        with pytest.raises(RuntimeError) as ei:
            whr._send(client, FILE_URL)
    assert str(ei.value) == "WHR request failed (InvalidURL)"


def test_latest_link_prefers_highest_revision():
    from app.connectors.whr import _latest_link
    base = "https://files.worldhappiness.report/"
    page = "".join(f'<a href="{base}{n}">x</a>' for n in (
        "WHR25_Data_Figure_2.1v2.xlsx", "WHR25_Data_Figure_2.1v3.xlsx",
        "WHR25_Data_Figure_2.1.xlsx", "WHR24_Data_Figure_2.1v9.xlsx"))
    assert _latest_link(page, DATA_PAGE) == base + "WHR25_Data_Figure_2.1v3.xlsx"
    page = "".join(f'<a href="{base}{n}">x</a>' for n in (
        "WHR26_Data_Figure_2.1v10.xlsx", "WHR26_Data_Figure_2.1v9.xlsx"))
    assert _latest_link(page, DATA_PAGE) == base + "WHR26_Data_Figure_2.1v10.xlsx"


def _hops(n):
    """FILE_URL redirects n times on site, then serves the file."""
    urls = [FILE_URL] + [f"https://files.worldhappiness.report/h{i}.xlsx" for i in range(1, n + 1)]
    for a, b in zip(urls, urls[1:]):
        respx.get(a).respond(302, headers={"location": b})
    respx.get(urls[-1]).respond(200, content=(FX / "figure.xlsx").read_bytes())


@respx.mock
def test_five_redirect_hops_are_followed(tmp_path):
    _hops(5)
    with httpx.Client() as client:
        Whr().download(client, tmp_path / "raw.zip", config={"url": FILE_URL})
    assert Whr().parse(tmp_path / "raw.zip").complete


@respx.mock
def test_six_redirect_hops_fail(tmp_path):
    _hops(6)
    with httpx.Client() as client, pytest.raises(RuntimeError, match="too many redirects"):
        Whr().download(client, tmp_path / "raw.zip", config={"url": FILE_URL})


@respx.mock
def test_pipeline_format_change_fails_and_keeps_data(db_session, session_factory):
    from sqlalchemy import select

    from app.core import pipeline
    from app.models import DataPoint, Run
    src = _source(db_session, "whr")
    respx.get(DATA_PAGE).respond(200, text=(FX / "data-sharing.html").read_text())
    route = respx.get(FILE_URL).respond(200, content=(FX / "figure.xlsx").read_bytes())
    first = pipeline.run_source(session_factory, "whr")
    assert first.status == "baseline", first.error

    def snapshot():
        return sorted(db_session.execute(
            select(DataPoint.indicator, DataPoint.country, DataPoint.period,
                   DataPoint.value_hash).where(DataPoint.source_id == src.id)).all())
    before = snapshot()
    assert len(before) > 100

    def edit(wb):
        wb.worksheets[0].cell(row=1, column=4).value = "Ladder score"
    route.respond(200, content=_edited(edit))
    second = pipeline.run_source(session_factory, "whr")
    assert second.status == "failed"
    assert "lacks columns" in second.error
    assert snapshot() == before
    assert db_session.get(Run, second.id).removed in (None, 0)
