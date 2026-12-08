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
POVERTY = "share-of-population-in-extreme-poverty"
VARS = {GDP: [1294305], DEATHS: [1269989, 1269974, 1270013], POVERTY: [1317781, 953903]}
BEST = 1269974  # deaths-in-armed-conflicts "Best estimate"
NO_FLAG = object()


def _fx_json(name):
    return json.loads((FX / name).read_text())


def _mock_config(slug, config="fixture"):
    route = respx.get(f"{SITE}/{slug}.config.json")
    if config == "fixture":
        route.mock(return_value=httpx.Response(200, json=_fx_json(f"{slug}.config.json")))
    elif config is None:
        route.mock(return_value=httpx.Response(404, json={"error": "not found"}))
    else:
        route.mock(return_value=config)
    return route


def _mock_chart(slug, csv_bytes=None, meta=None, indicator=None, indicators=None,
                config="fixture"):
    """indicator: fields set on every column's indicator metadata; indicators: {vid: fields}.
    A field set to NO_FLAG is removed."""
    respx.get(f"{SITE}/{slug}.metadata.json").mock(return_value=httpx.Response(
        200, json=meta if meta is not None else _fx_json(f"{slug}.metadata.json")))
    _mock_config(slug, config)
    for vid in VARS.get(slug, []):
        body = _fx_json(f"indicator-{vid}.json")
        body.update(indicator or {})
        body.update((indicators or {}).get(vid, {}))
        body = {k: v for k, v in body.items() if v is not NO_FLAG}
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
    assert c.raw_suffix == ".zip"
    assert not getattr(c, "requires_key", False) and not getattr(c, "credential_hosts", ())
    assert curated.supports_series(c)
    assert 20 <= len(c.DEFAULT_SERIES) <= 30
    assert len(set(c.DEFAULT_SERIES)) == len(c.DEFAULT_SERIES)
    assert all(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s) for s in c.DEFAULT_SERIES)
    assert c.area == "mixed"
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
        if call.request.url.path.endswith(".config.json"):
            assert not call.request.url.params
        elif call.request.url.host == "ourworldindata.org":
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
def test_not_redistributable_chart_is_a_series_failure(owid, tmp_path):
    _mock_chart(GDP, indicator={"nonRedistributable": True})
    _mock_chart(DEATHS)
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{GDP} (not redistributable)" in res.warnings[0]
    assert not [c for c in respx.calls if c.request.url.path.endswith(f"{GDP}.csv")]


@respx.mock
def test_redirect_to_renamed_chart_is_followed_on_site_only(owid, tmp_path):
    old = "military-expenditure-share-gdp"
    for ext in ("metadata.json", "config.json", "csv"):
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
    _mock_config(DEATHS)
    respx.get(url__regex=rf"{API}/.*").mock(return_value=httpx.Response(404))
    res = owid.parse(_fetch(owid, tmp_path, [DEATHS, GDP]))
    assert res.complete is False
    assert f"{DEATHS} (licence check failed (HTTP 404))" in res.warnings[0]


# --- licences --------------------------------------------------------------------------------

@respx.mock
def test_absent_flag_with_open_licences_is_allowed(owid, tmp_path):
    _mock_chart(GDP, indicator={"nonRedistributable": NO_FLAG})
    res = owid.parse(_fetch(owid, tmp_path, [GDP]))
    assert res.complete is True and res.warnings == []
    assert {r.dataset for r in res.rows} == {GDP}


@respx.mock
@pytest.mark.parametrize("flag", [NO_FLAG, None, "false"])
def test_absent_flag_with_unknown_licence_fails_the_series(owid, tmp_path, flag):
    _mock_chart(GDP)
    _mock_chart(DEATHS, indicators={BEST: {
        "nonRedistributable": flag,
        "origins": [{"producer": "X", "license": {"name": "2021 by Robert J. Barro"}}]}})
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{DEATHS} (licence unknown)" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {GDP}


@respx.mock
def test_absent_flag_with_no_origins_fails_the_series(owid, tmp_path):
    _mock_chart(GDP)
    _mock_chart(DEATHS, indicators={BEST: {"nonRedistributable": NO_FLAG, "origins": []}})
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{DEATHS} (licence unknown)" in res.warnings[0]


@respx.mock
def test_flag_false_with_unusual_licence_is_allowed(owid, tmp_path):
    _mock_chart(GDP, indicator={
        "origins": [{"producer": "X", "license": {"name": "2021 by Robert J. Barro"}}]})
    res = owid.parse(_fetch(owid, tmp_path, [GDP]))
    assert res.complete is True and res.warnings == []


@respx.mock
@pytest.mark.parametrize("name", [
    "SIPRI Terms and Conditions", "World Happiness Report - Data sharing policy",
    "JSTOR terms", "CC BY-NC-SA 3.0 IGO", "CC BY-ND 4.0", "© International Monetary Fund",
    "Copyright © UNICEF"])
def test_restrictive_licence_with_flag_false_skips_the_column_with_a_warning(
        owid, tmp_path, name):
    _mock_chart(DEATHS, indicators={BEST: {
        "nonRedistributable": False,
        "origins": [{"producer": "X", "license": {"name": "CC BY 4.0"}},
                    {"producer": "Y", "license": {"name": name}}]}})
    res = owid.parse(_fetch(owid, tmp_path, [DEATHS]))
    rows = list(res.rows)
    assert res.complete is True
    assert res.warnings == [
        f"{DEATHS}: column number_deaths_ongoing_conflicts__conflict_type_all skipped "
        f"(restrictive licence: {name})"]
    assert len({r.indicator for r in rows}) == 2  # the other two columns stay
    assert not [r for r in rows if r.indicator.endswith(":number_deaths_ongoing_conflicts"
                                                        "__conflict_type_all")]


@respx.mock
def test_mixed_columns_in_one_chart(owid, tmp_path):
    """One column flagged, one restrictive, one open: the open one is kept."""
    high, low = 1269989, 1270013
    _mock_chart(DEATHS, indicators={
        high: {"nonRedistributable": True},
        BEST: {"origins": [{"producer": "S", "license": {"name": "SIPRI Terms and Conditions"}}]},
        low: {"nonRedistributable": NO_FLAG}})
    res = owid.parse(_fetch(owid, tmp_path, [DEATHS]))
    rows = list(res.rows)
    assert {r.indicator for r in rows} == {
        f"{DEATHS}:number_deaths_ongoing_conflicts_low__conflict_type_all"}
    assert res.complete is True
    assert res.warnings == [
        f"{DEATHS}: column number_deaths_ongoing_conflicts_high__conflict_type_all skipped "
        "(not redistributable)",
        f"{DEATHS}: column number_deaths_ongoing_conflicts__conflict_type_all skipped "
        "(restrictive licence: SIPRI Terms and Conditions)"]


@respx.mock
def test_chart_with_only_restrictive_columns_fails_with_that_reason(owid, tmp_path):
    _mock_chart(GDP)
    _mock_chart(DEATHS, indicator={
        "origins": [{"producer": "S", "license": {"name": "SIPRI Terms and Conditions"}}]})
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{DEATHS} (restrictive licence)" in res.warnings[0]


@respx.mock
def test_licence_lookups_are_cached_per_run(owid, tmp_path):
    meta = _fx_json(f"{GDP}.metadata.json")
    _mock_chart(GDP)
    respx.get(f"{SITE}/gdp-copy.metadata.json").mock(return_value=httpx.Response(200, json=meta))
    _mock_config("gdp-copy", httpx.Response(200, json=_fx_json(f"{GDP}.config.json")))
    respx.get(f"{SITE}/gdp-copy.csv").mock(return_value=httpx.Response(
        200, content=(FX / f"{GDP}.csv").read_bytes()))
    _fetch(owid, tmp_path, [GDP, "gdp-copy"])
    assert len([c for c in respx.calls if c.request.url.host == "api.ourworldindata.org"]) == 1


# --- scatter companions (config.json) --------------------------------------------------------

@respx.mock
def test_config_y_dimensions_drop_scatter_companions_before_licence_lookups(owid, tmp_path):
    _mock_chart(POVERTY)
    res = owid.parse(_fetch(owid, tmp_path, [POVERTY]))
    rows = list(res.rows)
    head = f"{POVERTY}:headcount_ratio__ppp_version_2021__poverty_line_300__welfare_type_" \
           "income_or_consumption__table_income_or_consumption_consolidated__survey_" \
           "comparability_no_spells"
    assert {r.indicator for r in rows} == {head}
    assert _get(rows, head, "IND", "2023").value == "2.572406642138958"
    assert _get(rows, head, "World", "2000") is not None
    looked_up = {c.request.url.path for c in respx.calls
                 if c.request.url.host == "api.ourworldindata.org"}
    assert looked_up == {"/v1/indicators/1317781.metadata.json"}  # not population (x)


@respx.mock
@pytest.mark.parametrize("config", [None, httpx.Response(200, json={"dimensions": "?"})])
def test_config_missing_or_unreadable_keeps_all_columns(owid, tmp_path, config):
    _mock_chart(POVERTY, config=config)
    res = owid.parse(_fetch(owid, tmp_path, [POVERTY]))
    assert res.complete is True
    assert len({r.indicator for r in res.rows}) == 2  # headcount and population


@respx.mock
@pytest.mark.parametrize("config, reason", [
    (httpx.Response(200, text="<html>x</html>"), "HTML page, not JSON"),
    (httpx.Response(200, text="not json at all"), "not JSON")])
def test_config_html_or_not_json_fails_the_chart(owid, tmp_path, config, reason):
    """Only a 404 means "no config, keep every column": an HTML or broken answer is an
    error page, so the chart fails (incomplete run) rather than tracking stray columns."""
    _mock_chart(POVERTY, config=config)
    _mock_chart(GDP)
    res = owid.parse(_fetch(owid, tmp_path, [POVERTY, GDP]))
    assert res.complete is False
    assert f"{POVERTY} ({reason})" in res.warnings[0]


# --- retries ---------------------------------------------------------------------------------

@pytest.fixture
def sleeps(monkeypatch):
    got: list[float] = []
    monkeypatch.setattr("app.connectors.owid.time.sleep", got.append)
    return got


@respx.mock
@pytest.mark.parametrize("status", [429, 503])
def test_one_retry_after_429_or_5xx_succeeds(owid, tmp_path, sleeps, status):
    _mock_chart(GDP)
    respx.get(f"{SITE}/{GDP}.csv").mock(side_effect=[
        httpx.Response(status, headers={"retry-after": "7"}),
        httpx.Response(200, content=(FX / f"{GDP}.csv").read_bytes())])
    res = owid.parse(_fetch(owid, tmp_path, [GDP]))
    assert res.complete is True and list(res.rows)
    assert sleeps == [7]


@respx.mock
def test_retry_after_is_capped_and_defaults(owid, tmp_path, sleeps):
    _mock_chart(GDP)
    respx.get(f"{SITE}/{GDP}.csv").mock(side_effect=[
        httpx.Response(503, headers={"retry-after": "3600"}),
        httpx.Response(200, content=(FX / f"{GDP}.csv").read_bytes())])
    respx.get(f"{SITE}/{GDP}.metadata.json").mock(side_effect=[
        httpx.Response(502),
        httpx.Response(200, json=_fx_json(f"{GDP}.metadata.json"))])
    owid.parse(_fetch(owid, tmp_path, [GDP]))
    assert sleeps == [Owid.RETRY_PAUSE, 30]


@respx.mock
def test_5xx_after_the_retry_fails_only_that_series(owid, tmp_path, sleeps):
    _mock_chart(GDP)
    _mock_chart(DEATHS)
    respx.get(f"{SITE}/{DEATHS}.csv").mock(return_value=httpx.Response(503))
    res = owid.parse(_fetch(owid, tmp_path, [GDP, DEATHS]))
    assert res.complete is False and f"{DEATHS} (HTTP 503)" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {GDP}
    assert len([c for c in respx.calls if c.request.url.path.endswith(f"{DEATHS}.csv")]) == 2


@respx.mock
def test_429_after_the_retry_fails_the_run(owid, tmp_path, sleeps):
    _mock_chart(GDP)
    respx.get(f"{SITE}/{GDP}.csv").mock(return_value=httpx.Response(429))
    with pytest.raises(RuntimeError, match="OWID HTTP 429"):
        _fetch(owid, tmp_path, [GDP])
    assert not (tmp_path / "raw.zip").exists()


@respx.mock
def test_transport_error_fails_the_run(owid, tmp_path, sleeps):
    _mock_chart(GDP)
    respx.get(f"{SITE}/{GDP}.csv").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(RuntimeError, match=r"OWID request failed \(ReadTimeout\)"):
        _fetch(owid, tmp_path, [GDP])
    assert not (tmp_path / "raw.zip").exists()
