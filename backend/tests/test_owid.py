import json
import re
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from app.connectors import curated, registry
from app.connectors.owid import Owid
from app.connectors.registry import CONNECTORS
from app.core import pipeline
from app.models import Source

FX = Path(__file__).parent / "fixtures" / "owid"
SITE = "https://ourworldindata.org/grapher"
API = "https://api.ourworldindata.org/v1/indicators"
GDP = "gdp-per-capita-worldbank"
DEATHS = "deaths-in-armed-conflicts"
VARS = {GDP: [1294305], DEATHS: [1269989, 1269974, 1270013]}


def _mock_chart(slug, csv_bytes=None, meta=None, indicator=None):
    respx.get(f"{SITE}/{slug}.metadata.json").mock(return_value=httpx.Response(
        200, json=meta if meta is not None
        else json.loads((FX / f"{slug}.metadata.json").read_text())))
    for vid in VARS.get(slug, []):
        body = json.loads((FX / f"indicator-{vid}.json").read_text())
        if indicator:
            body.update(indicator)
        respx.get(f"{API}/{vid}.metadata.json").mock(return_value=httpx.Response(200, json=body))
    respx.get(f"{SITE}/{slug}.csv").mock(return_value=httpx.Response(
        200, content=csv_bytes if csv_bytes is not None else (FX / f"{slug}.csv").read_bytes(),
        headers={"content-type": "text/csv"}))


def _mock_unknown(slug):
    respx.get(f"{SITE}/{slug}.metadata.json").mock(return_value=httpx.Response(
        404, json={"error": "not found"}))
    respx.get(f"{SITE}/{slug}.csv").mock(return_value=httpx.Response(404))


@pytest.fixture
def owid(monkeypatch):
    c = Owid()
    monkeypatch.setattr(c, "PAUSE", 0)
    return c


def _fetch(owid, tmp_path, series):
    raw = tmp_path / "raw.zip"
    with httpx.Client() as client:
        owid.download(client, raw, series=series)
    return raw


def _get(rows, indicator, country, period):
    hit = [r for r in rows if (r.indicator, r.country, r.period) == (indicator, country, period)]
    assert len(hit) <= 1
    return hit[0] if hit else None


def test_registered_curated_keyless():
    c = CONNECTORS["owid"]
    assert c.raw_suffix == ".zip" and c.area == "social"
    assert not getattr(c, "requires_key", False) and not getattr(c, "credential_hosts", ())
    assert curated.supports_series(c)
    assert 20 <= len(c.DEFAULT_SERIES) <= 30
    assert len(set(c.DEFAULT_SERIES)) == len(c.DEFAULT_SERIES)
    assert all(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s) for s in c.DEFAULT_SERIES)
    assert "Our World in Data" in c.attribution and "CC BY 4.0" in c.attribution


@respx.mock
def test_download_and_parse(owid, tmp_path):
    _mock_chart(GDP)
    _mock_chart(DEATHS)
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    rows = list(res.rows)
    assert res.complete is True and res.warnings == []
    assert res.series == [GDP, DEATHS]
    assert {r.dataset for r in rows} == {GDP, DEATHS}
    gdp = f"{GDP}:ny_gdp_pcap_pp_kd"
    assert _get(rows, gdp, "AFG", "2024").value == "1964.4523"
    assert _get(rows, gdp, "AFG", "2025") is None  # no row in the source
    assert _get(rows, gdp, "World", "2025").value == "21913.51"  # OWID_WRL kept as World
    assert _get(rows, gdp, "XKX", "2025").value == "16461.295"  # Kosovo
    assert not [r for r in rows if r.country.startswith(("OWID_", "UCDP_")) or not r.country]
    assert {r.indicator for r in rows if r.dataset == GDP} == {gdp}  # owid_region dropped
    best = f"{DEATHS}:number_deaths_ongoing_conflicts__conflict_type_all"
    assert _get(rows, best, "AFG", "1989").value == "5411"
    assert _get(rows, best, "World", "2025").value == "244579"
    assert {r.country for r in rows if r.dataset == DEATHS} == {"AFG", "World"}
    assert len({r.indicator for r in rows if r.dataset == DEATHS}) == 3
    metas = {m.code: m for m in res.indicators}
    assert metas[gdp].name == "GDP per capita"
    assert metas[gdp].unit == "international-$ in 2021 prices"
    assert "CC BY 4.0" in metas[gdp].description
    assert metas[best].name == "Deaths in armed conflicts: Best estimate"
    assert res.vintage == "Our World in Data (latest update 2026-07-27)"


@respx.mock
def test_requests_use_csv_options_user_agent_and_stay_on_site(owid, tmp_path):
    _mock_chart(GDP)
    _fetch(owid, tmp_path, [GDP])
    hosts = {c.request.url.host for c in respx.calls}
    assert hosts <= {"ourworldindata.org", "api.ourworldindata.org"}
    for call in respx.calls:
        assert call.request.headers["user-agent"] == "KPI-Monitor/1.0"
        if call.request.url.host == "ourworldindata.org":
            assert dict(call.request.url.params) == {
                "v": "1", "csvType": "full", "useColumnShortNames": "true"}


def test_parse_is_deterministic(owid, tmp_path):
    raw = FX / "raw_sample.zip"
    a, b = owid.parse(raw), owid.parse(raw)
    assert a.complete is False and "no-such-chart (unknown chart)" in a.warnings[0]
    assert list(a.rows) == list(b.rows)
    assert a.indicators == b.indicators and a.vintage == b.vintage


@respx.mock
def test_unknown_slug_is_a_series_failure(owid, tmp_path):
    _mock_chart(GDP)
    _mock_unknown("no-such-chart")
    res = owid.parse(_fetch(owid, tmp_path, [GDP, "no-such-chart"]))
    assert res.complete is False
    assert res.warnings[0].startswith("incomplete: 1 of 2 series failed: no-such-chart")
    assert "unknown chart" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {GDP}


@respx.mock
def test_badly_formed_slug_fails_without_a_request(owid, tmp_path):
    _mock_chart(GDP)
    res = owid.parse(_fetch(owid, tmp_path, [GDP, "../admin?x=1"]))
    assert res.complete is False and "not a chart slug" in res.warnings[0]
    assert all("admin" not in str(c.request.url) for c in respx.calls)


@respx.mock
def test_all_series_failed_fails_the_run(owid, tmp_path):
    _mock_unknown("nope")
    with pytest.raises(curated.AllSeriesFailed):
        owid.parse(_fetch(owid, tmp_path, ["nope"]))


@respx.mock
def test_html_200_instead_of_csv_is_a_clear_series_failure(owid, tmp_path):
    _mock_chart(GDP)
    _mock_chart(DEATHS, csv_bytes=b"<!doctype html><html><body>Just a moment...</body></html>")
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False
    assert f"{DEATHS} (HTML page, not CSV)" in res.warnings[0]


@respx.mock
def test_html_200_instead_of_metadata_is_a_clear_series_failure(owid, tmp_path):
    _mock_chart(GDP)
    respx.get(f"{SITE}/{DEATHS}.metadata.json").mock(return_value=httpx.Response(
        200, text="<html>maintenance</html>", headers={"content-type": "text/html"}))
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and "HTML page, not JSON" in res.warnings[0]


@respx.mock
def test_renamed_column_is_a_series_failure(owid, tmp_path):
    csv_bytes = (FX / f"{GDP}.csv").read_bytes().replace(b"ny_gdp_pcap_pp_kd", b"gdp_new")
    _mock_chart(GDP, csv_bytes=csv_bytes)
    _mock_chart(DEATHS)
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{GDP} (column ny_gdp_pcap_pp_kd missing)" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {DEATHS}


@respx.mock
def test_chart_with_only_aggregates_is_a_series_failure(owid, tmp_path):
    lines = (FX / f"{GDP}.csv").read_text().splitlines()
    only_hic = "\n".join([lines[0]] + [ln for ln in lines if ",OWID_HIC," in ln]) + "\n"
    _mock_chart(GDP, csv_bytes=only_hic.encode())
    _mock_chart(DEATHS)
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{GDP} (no rows)" in res.warnings[0]


@respx.mock
def test_not_redistributable_chart_is_skipped(owid, tmp_path):
    _mock_chart(GDP, indicator={"nonRedistributable": True})
    _mock_chart(DEATHS)
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{GDP} (not redistributable)" in res.warnings[0]
    assert not [c for c in respx.calls if c.request.url.path.endswith(f"{GDP}.csv")]


@respx.mock
def test_redirect_to_renamed_chart_is_followed_on_site_only(owid, tmp_path):
    old = "military-expenditure-share-gdp"
    for ext in ("metadata.json", "csv"):
        respx.get(f"{SITE}/{old}.{ext}").mock(return_value=httpx.Response(
            301, headers={"location": f"{SITE}/{GDP}.{ext}?v=1&csvType=full"
                                      "&useColumnShortNames=true"}))
    _mock_chart(GDP)
    respx.get(f"{SITE}/evil.metadata.json").mock(return_value=httpx.Response(
        302, headers={"location": "https://example.com/x.json"}))
    off = respx.get("https://example.com/x.json").mock(return_value=httpx.Response(200, json={}))
    res = owid.parse(_fetch(owid, tmp_path, [old, "evil"]))
    assert res.complete is False and "evil (redirect off site)" in res.warnings[0]
    assert not off.called
    rows = list(res.rows)
    assert {r.dataset for r in rows} == {old}
    assert _get(rows, f"{old}:ny_gdp_pcap_pp_kd", "DEU", "2025") is not None


@respx.mock
@pytest.mark.parametrize("status", [429, 503])
def test_rate_limit_or_server_error_fails_the_run(owid, tmp_path, status):
    respx.get(url__regex=r".*").mock(return_value=httpx.Response(status))
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        _fetch(owid, tmp_path, [GDP])
    assert not (tmp_path / "raw.zip").exists()


@respx.mock
def test_network_error_text_is_not_leaked(owid, tmp_path):
    respx.get(url__regex=r".*").mock(side_effect=httpx.ConnectError(
        "boom https://ourworldindata.org/grapher/secret-path"))
    with pytest.raises(RuntimeError) as e:
        _fetch(owid, tmp_path, [GDP])
    assert str(e.value) == "OWID request failed (ConnectError)"


def test_parse_rejects_a_non_owid_raw_file(owid, tmp_path):
    p = tmp_path / "raw.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("composite.csv", "a,b\n")
    with pytest.raises(ValueError, match="not an OWID raw file"):
        owid.parse(p)


# --- through the pipeline --------------------------------------------------------------------

@pytest.fixture
def piped(db_session, session_factory, monkeypatch):
    src = Source(slug="owid", name="Our World in Data", area="social", access="url",
                 config={"series": [GDP, "no-such-chart"]})
    db_session.add(src)
    db_session.flush()
    conn = Owid()
    conn.PAUSE = 0
    monkeypatch.setitem(registry.CONNECTORS, "owid", conn)
    return src, session_factory


@respx.mock
def test_pipeline_unknown_slug_gives_an_incomplete_run(piped):
    src, sf = piped
    _mock_chart(GDP)
    _mock_unknown("no-such-chart")
    run = pipeline.run_source(sf, "owid")
    assert run.status == "baseline", run.error
    assert "incomplete: 1 of 2 series failed: no-such-chart (unknown chart)" in run.error


@respx.mock
def test_licence_lookup_failure_is_a_series_failure(owid, tmp_path):
    _mock_chart(GDP)
    respx.get(f"{SITE}/{DEATHS}.metadata.json").mock(return_value=httpx.Response(
        200, json=json.loads((FX / f"{DEATHS}.metadata.json").read_text())))
    respx.get(url__regex=rf"{API}/.*").mock(return_value=httpx.Response(404))
    res = owid.parse(_fetch(owid, tmp_path, [DEATHS, GDP]))
    assert res.complete is False
    assert f"{DEATHS} (licence check failed (HTTP 404))" in res.warnings[0]
