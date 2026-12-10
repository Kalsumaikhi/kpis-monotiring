"""Catalogue search and series checks (Plan: Claude KPI assistant, Task 2).

Fixtures in fixtures/assist/ are real responses trimmed to a few KB, fetched 2026-12-08,
except FRED (no key available: built from the examples in FRED's API docs) and IMF (imf.org
refuses this environment: the existing fixtures/imf/indicators.json, verified 2026-11-24).
"""

import json
from pathlib import Path

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import select

from app import credentials as creds
from app.assist import catalogue
from app.connectors.fred import Fred
from app.connectors.imf_weo import ImfWeo
from app.connectors.oecd import Oecd
from app.connectors.owid import Owid
from app.connectors.uis import Uis
from app.connectors.unctad import Unctad
from app.connectors.who_gho import WhoGho
from app.connectors.worldbank_wdi import WorldBankWDI
from app.models import Credential, Indicator, Source

FX = Path(__file__).parent / "fixtures" / "assist"
FRED = "https://api.stlouisfed.org/fred"
OECD = "https://sdmx.oecd.org/public/rest"
WHO = "https://ghoapi.azureedge.net/api"
UIS = "https://api.uis.unesco.org/api/public"
OWID = "https://ourworldindata.org"
UNCTAD = "https://unctadstat-api.unctad.org"
WB = "https://api.worldbank.org/v2"
IMF = "https://www.imf.org/external/datamapper/api/v1"
FRED_KEY = "abcdefghij0123456789abcdefghij01"


def _fx(name: str):
    return json.loads((FX / name).read_text())


def _ok(name: str) -> httpx.Response:
    return httpx.Response(200, json=_fx(name))


@pytest.fixture
def client():
    with httpx.Client() as c:
        yield c


def _source(session, slug, **kw) -> Source:
    src = session.scalar(select(Source).where(Source.slug == slug))
    if src is None:
        src = Source(slug=slug, name=slug, area="economic", access="api")
        session.add(src)
    for k, v in kw.items():
        setattr(src, k, v)
    session.flush()
    return src


# --- connector methods ---------------------------------------------------------------------

def test_fred_search_needs_key(client):
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=FRED)
        with pytest.raises(catalogue.NeedsKey):
            Fred().search(client, "unemployment")
        with pytest.raises(catalogue.NeedsKey):
            Fred().check(client, "UNRATE")
        assert not route.called


@respx.mock
def test_fred_search_and_check(client):
    search = respx.get(f"{FRED}/series/search").mock(return_value=_ok("fred_series_search.json"))
    got = Fred().search(client, "monetary services", key=FRED_KEY)
    assert got[0] == {"id": "MSIM2", "name": "Monetary Services Index: M2 (preferred)",
                      "unit": "Billions of Dollars", "coverage": "1967-2013, Monthly"}
    req = search.calls.last.request
    assert req.url.params["search_text"] == "monetary services"
    assert req.url.params["api_key"] == FRED_KEY
    assert req.headers["User-Agent"] == "KPI-Monitor/1.0"

    respx.get(f"{FRED}/series").mock(return_value=httpx.Response(
        200, content=(Path(__file__).parent / "fixtures/fred/series_UNRATE.json").read_bytes()))
    obs = respx.get(f"{FRED}/series/observations").mock(return_value=_ok("fred_obs_last.json"))
    res = Fred().check(client, "UNRATE", key=FRED_KEY)
    assert res == {"ok": True, "name": "Unemployment Rate", "latest_period": "2012-01-01",
                   "latest_value": "15693.1", "fetched": True, "error": None}
    p = obs.calls.last.request.url.params
    assert p["sort_order"] == "desc" and p["limit"] == "1" and p["series_id"] == "UNRATE"


@respx.mock
def test_fred_unknown_series(client):
    respx.get(f"{FRED}/series").mock(return_value=httpx.Response(
        400, json={"error_code": 400, "error_message": "Bad Request.  The series does not exist."}))
    res = Fred().check(client, "NOPE", key=FRED_KEY)
    assert res["ok"] is False and res["error"] == "unknown id"


@respx.mock
def test_oecd_check_uses_one_observation(client):
    meta = respx.get(f"{OECD}/dataflow/OECD.SDD.STES/DSD_STES%40DF_CLI/latest").mock(
        return_value=_ok("oecd_dataflow_cli.json"))
    data = respx.get(url__startswith=f"{OECD}/data/").mock(return_value=httpx.Response(
        200, content=(FX / "oecd_last.csv").read_bytes()))
    res = Oecd().check(client, "OECD.SDD.STES,DSD_STES@DF_CLI/USA.M.LI......")
    assert res == {"ok": True, "name": "Composite leading indicators",
                   "latest_period": "2026-11", "latest_value": "100.8546", "fetched": True,
                   "error": None}
    assert meta.called
    req = data.calls.last.request
    assert req.url.params["lastNObservations"] == "1"
    assert req.url.raw_path.startswith(
        b"/public/rest/data/OECD.SDD.STES%2CDSD_STES%40DF_CLI/USA.M.LI......")


@respx.mock
def test_oecd_check_unknown_flow(client):
    respx.get(url__startswith=f"{OECD}/dataflow/").mock(
        return_value=httpx.Response(404, text="No Results Found"))
    data = respx.get(url__startswith=f"{OECD}/data/")
    res = Oecd().check(client, "OECD.SDD.STES,DSD_STES@DF_NOPE")
    assert res["ok"] is False and res["error"] == "unknown id"
    assert not data.called


@respx.mock
def test_oecd_search(client):
    respx.get(f"{OECD}/dataflow/all/all/latest").mock(return_value=_ok("oecd_dataflows.json"))
    got = Oecd().search(client, "unemployment rates")
    assert [g["id"] for g in got] == ["OECD.EDU.IMEP,DSD_EAG_LSO_EA@DF_LSO_NEAC_UNEMP",
                                      "OECD.EDU.IMEP,DSD_EAG_LSO_EA@DF_LSO_NEAC_UNEMP_FIELD"]
    assert Oecd().search(client, "composite leading")[0]["id"] == \
        "OECD.SDD.STES,DSD_STES@DF_CLI"


@respx.mock
def test_who_search_matches_name(client):
    route = respx.get(f"{WHO}/Indicator").mock(return_value=_ok("who_search.json"))
    got = WhoGho().search(client, "Life expectancy")
    assert {"id": "WHOSIS_000001", "name": "Life expectancy at birth (years)", "unit": None,
            "coverage": None} in got
    flt = route.calls.last.request.url.params["$filter"]
    assert flt == ("contains(tolower(IndicatorName),'life') and "
                   "contains(tolower(IndicatorName),'expectancy')")
    # a quote in the query cannot break out of the OData string
    WhoGho().search(client, "o'brien")
    assert "'o''brien'" in route.calls.last.request.url.params["$filter"]


@respx.mock
def test_who_check(client):
    respx.get(f"{WHO}/Indicator").mock(return_value=_ok("who_indicator.json"))
    top = respx.get(f"{WHO}/WHOSIS_000001").mock(return_value=_ok("who_top1.json"))
    res = WhoGho().check(client, "WHOSIS_000001")
    assert res == {"ok": True, "name": "Life expectancy at birth (years)",
                   "latest_period": "2023", "latest_value": "65.2", "fetched": True,
                   "error": None}
    assert top.calls.last.request.url.params["$top"] == "1"


@respx.mock
def test_who_check_unknown(client):
    respx.get(f"{WHO}/Indicator").mock(return_value=_ok("who_indicator_empty.json"))
    res = WhoGho().check(client, "NOPE_X")
    assert res["ok"] is False and res["error"] == "unknown id"


@respx.mock
def test_uis_check(client):
    respx.get(f"{UIS}/definitions/indicators").mock(return_value=_ok("uis_definitions.json"))
    res = Uis().check(client, "CR.1")
    assert res == {"ok": True, "name": "Completion rate, primary education, both sexes (%)",
                   "latest_period": "2026", "latest_value": None, "fetched": False,
                   "error": None}
    assert Uis().check(client, "NOPE.1")["error"] == "unknown id"
    got = Uis().search(client, "completion rate")
    assert [g["id"] for g in got] == ["CR.1", "CR.2", "CR.3"]
    assert got[0]["coverage"] == "1990-2026"


@respx.mock
def test_owid_check_config(client):
    respx.get(f"{OWID}/grapher/population.config.json").mock(
        return_value=_ok("owid_population.config.json"))
    res = Owid().check(client, "population")
    assert res == {"ok": True, "name": "Population", "latest_period": None,
                   "latest_value": None, "fetched": False, "error": None}
    # multi-dimensional charts have no config.json; their metadata.json confirms them
    respx.get(f"{OWID}/grapher/gini-coefficient-wb.config.json").mock(
        return_value=httpx.Response(404, json={"status": 404, "error": "Not found"}))
    respx.get(f"{OWID}/grapher/gini-coefficient-wb.metadata.json").mock(
        return_value=_ok("owid_gini.metadata.json"))
    assert Owid().check(client, "gini-coefficient-wb")["name"] == "Gini coefficient"
    respx.get(f"{OWID}/grapher/no-such-chart.config.json").mock(
        return_value=httpx.Response(404, json={"status": 404, "error": "Not found"}))
    respx.get(f"{OWID}/grapher/no-such-chart.metadata.json").mock(
        return_value=httpx.Response(404, json={"status": 404, "error": "Not found"}))
    assert Owid().check(client, "no-such-chart")["error"] == "unknown id"
    assert Owid().check(client, "Not A Slug")["error"] == "malformed id"


@respx.mock
def test_owid_search(client):
    route = respx.get(f"{OWID}/api/search").mock(return_value=_ok("owid_search.json"))
    got = Owid().search(client, "military expenditure")
    assert route.calls.last.request.url.params["q"] == "military expenditure"
    assert got[1] == {"id": "military-spending-as-a-share-of-gdp-sipri",
                      "name": "Military spending as a share of GDP (Shorter-term data from SIPRI)",
                      "unit": None,
                      "coverage": "Stockholm International Peace Research Institute (2026)"}


@respx.mock
def test_unctad_check_report_listed(client):
    respx.get(f"{UNCTAD}/api/reportMetadata/US.GDPTotal/bulkDownloadFiles").mock(
        return_value=_ok("unctad_files.json"))
    respx.get(f"{UNCTAD}/api/reportMetadata/US.GDPTotal/titleAndPublicationDate").mock(
        return_value=_ok("unctad_title.json"))
    res = Unctad().check(client, "US.GDPTotal")
    assert res == {"ok": True, "name": "Gross domestic product: Total and per capita - Annual",
                   "latest_period": "2025", "latest_value": None, "fetched": False,
                   "error": None}
    respx.get(f"{UNCTAD}/api/reportMetadata/US.Nope/bulkDownloadFiles").mock(
        return_value=httpx.Response(200, json=[]))
    assert Unctad().check(client, "US.Nope")["error"] == "unknown id"


@respx.mock
def test_unctad_search(client):
    respx.get(f"{UNCTAD}/api/datacenter").mock(return_value=_ok("unctad_datacenter.json"))
    got = Unctad().search(client, "gross domestic product")
    assert "US.GDPTotal" in [g["id"] for g in got]


@respx.mock
def test_wdi_search(client):
    route = respx.get(url__startswith=f"{WB}/sources/2/concepts/series/search/").mock(
        return_value=_ok("wdi_search.json"))
    got = WorldBankWDI().search(client, "military expenditure")
    assert route.calls.last.request.url.raw_path.startswith(
        b"/v2/sources/2/concepts/series/search/military%20expenditure")
    assert {"id": "MS.MIL.XPND.GD.ZS", "name": "Military expenditure (% of GDP)",
            "unit": None, "coverage": None} in got
    assert all(g["name"] != g["id"] for g in got)  # entries without a name are left out


@respx.mock
def test_imf_search(client):
    respx.get(f"{IMF}/indicators").mock(return_value=httpx.Response(
        200, content=(Path(__file__).parent / "fixtures/imf/indicators.json").read_bytes()))
    got = ImfWeo().search(client, "gdp current")
    assert got == [{"id": "NGDPD", "name": "GDP, current prices",
                    "unit": "Billions of U.S. dollars",
                    "coverage": "World Economic Outlook (October 2026)"}]


# --- catalogue.py -----------------------------------------------------------------------------

def test_series_sources():
    assert catalogue.SERIES_SOURCES == frozenset(
        {"fred", "oecd", "unctad", "who-gho", "uis", "owid"})


def test_list_sources(db_session):
    _source(db_session, "fred", enabled=False)
    db_session.add(Source(slug="my-site", name="My site", area="mixed", access="watch"))
    db_session.flush()
    got = catalogue.list_sources(db_session)
    fred = next(s for s in got["builtin"] if s["slug"] == "fred")
    assert fred == {"slug": "fred", "name": "FRED (St. Louis Fed)", "area": "economic",
                    "supports_series": True, "requires_key": True, "requires_licence": False,
                    "key_set": False, "enabled": False}
    assert "My site" in got["custom"]
    assert not any(s["slug"] == "my-site" for s in got["builtin"])


def test_search_catalogue_tracked_from_indicators(db_session, client):
    src = _source(db_session, "sipri-milex")
    db_session.add_all([
        Indicator(source_id=src.id, code="milex_usd", name="Military expenditure (current US$)"),
        Indicator(source_id=src.id, code="milex_gdp", name="Military expenditure, share of GDP"),
        Indicator(source_id=src.id, code="arms", name="Arms imports"),
    ])
    db_session.flush()
    with respx.mock:  # no request: SIPRI has no catalogue search
        got = catalogue.search_catalogue(db_session, client, "sipri-milex", "military expenditure")
    assert got["matches"] == []
    assert sorted(t["code"] for t in got["tracked"]) == ["milex_gdp", "milex_usd"]
    assert catalogue.find_covered(db_session, "sipri-milex", "arms") == [
        {"code": "arms", "name": "Arms imports", "unit": None}]
    # LIKE wildcards in the query are literal
    assert catalogue.find_covered(db_session, "sipri-milex", "%") == []


def test_search_catalogue_needs_key(db_session, client):
    _source(db_session, "fred")
    with respx.mock:
        got = catalogue.search_catalogue(db_session, client, "fred", "unemployment")
    assert got == {"error": "needs key to search"}


def test_search_catalogue_passes_source_key(db_session, client, monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())
    cred = Credential(name="FRED", kind="query", param_name="api_key",
                      secret_enc=creds.encrypt(FRED_KEY))
    db_session.add(cred)
    db_session.flush()
    _source(db_session, "fred", credential_id=cred.id)
    with respx.mock:
        route = respx.get(f"{FRED}/series/search").mock(
            return_value=_ok("fred_series_search.json"))
        got = catalogue.search_catalogue(db_session, client, "fred", "monetary")
    assert got["matches"][0]["id"] == "MSIM2"
    assert route.calls.last.request.url.params["api_key"] == FRED_KEY


def test_check_series_rejects_bad_id(db_session, client):
    with respx.mock(assert_all_called=False) as router:
        route = router.route()
        got = catalogue.check_series(db_session, client, "who-gho", "a\tb")
        assert got["ok"] is False and got["error"]
        got = catalogue.check_series(db_session, client, "who-gho", "a b")
        assert got["ok"] is False and got["error"]
        assert not route.called


def test_check_series_no_check(db_session, client):
    got = catalogue.check_series(db_session, client, "worldbank-wdi", "NY.GDP.MKTP.CD")
    assert got["ok"] is False and got["error"] == "no check available"


@respx.mock
def test_check_series_runs_connector_check(db_session, client):
    respx.get(f"{UIS}/definitions/indicators").mock(return_value=_ok("uis_definitions.json"))
    got = catalogue.check_series(db_session, client, "uis", "CR.2")
    assert got["ok"] is True and got["fetched"] is False


def test_http_error_reports_type_only(db_session, client):
    with respx.mock:
        respx.get(f"{WHO}/Indicator").mock(return_value=httpx.Response(503, text="down"))
        got = catalogue.search_catalogue(db_session, client, "who-gho", "life")
        assert got == {"error": "HTTPStatusError (HTTP 503)"}
        got = catalogue.check_series(db_session, client, "who-gho", "WHOSIS_000001")
        assert got["ok"] is False and got["error"] == "HTTPStatusError (HTTP 503)"
        respx.get(f"{UIS}/definitions/indicators").mock(
            side_effect=httpx.ConnectTimeout("timed out reaching https://api.uis.unesco.org/x"))
        got = catalogue.search_catalogue(db_session, client, "uis", "literacy")
        assert got == {"error": "ConnectTimeout"}


def test_fred_key_rejected_is_reported(db_session, client, monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())
    cred = Credential(name="FRED", kind="query", param_name="api_key",
                      secret_enc=creds.encrypt(FRED_KEY))
    db_session.add(cred)
    db_session.flush()
    _source(db_session, "fred", credential_id=cred.id)
    with respx.mock:
        respx.get(f"{FRED}/series/search").mock(return_value=httpx.Response(400, json={
            "error_code": 400,
            "error_message": "Bad Request.  The value for variable api_key is not registered."}))
        got = catalogue.search_catalogue(db_session, client, "fred", "gdp")
    assert got == {"error": "key rejected (HTTP 400)"}
    assert FRED_KEY not in json.dumps(got)


# --- fix round 1 ------------------------------------------------------------------------------

from app.connectors import search as lookup  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_cache():
    lookup.clear_cache()
    yield
    lookup.clear_cache()


@respx.mock
def test_oecd_check_bare_dataflow_makes_no_data_request(client):
    meta = respx.get(f"{OECD}/dataflow/OECD.SDD.STES/DSD_STES%40DF_CLI/latest").mock(
        return_value=_ok("oecd_dataflow_cli.json"))
    data = respx.get(url__startswith=f"{OECD}/data/")
    res = Oecd().check(client, "OECD.SDD.STES,DSD_STES@DF_CLI")
    assert res == {"ok": True, "name": "Composite leading indicators", "latest_period": None,
                   "latest_value": None, "fetched": False, "error": None}
    assert meta.called and not data.called


def test_cached_reuses_value_until_expiry(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(lookup, "clock", lambda: now[0])
    calls = []

    def loader():
        calls.append(1)
        return len(calls)

    assert lookup.cached("k", 600, loader) == 1
    now[0] += 599
    assert lookup.cached("k", 600, loader) == 1
    now[0] += 2
    assert lookup.cached("k", 600, loader) == 2


def test_cached_never_stores_an_error():
    def boom():
        raise ValueError("x")

    with pytest.raises(ValueError):
        lookup.cached("e", 600, boom)
    assert lookup.cached("e", 600, lambda: "ok") == "ok"


@pytest.mark.parametrize("slug,path,fixture", [
    ("uis", f"{UIS}/definitions/indicators", "uis_definitions.json"),
    ("oecd", f"{OECD}/dataflow/all/all/latest", "oecd_dataflows.json"),
    ("unctad", f"{UNCTAD}/api/datacenter", "unctad_datacenter.json"),
    ("imf-weo", f"{IMF}/indicators", None),
    ("worldbank-wdi", f"{WB}/sources/2/concepts/series/search/", "wdi_search.json"),
])
def test_catalogue_download_is_cached(client, monkeypatch, slug, path, fixture):
    from app.connectors.registry import CONNECTORS

    now = [0.0]
    monkeypatch.setattr(lookup, "clock", lambda: now[0])
    body = _fx(fixture) if fixture else json.loads(
        (Path(__file__).parent / "fixtures/imf/indicators.json").read_text())
    with respx.mock:
        route = respx.get(url__startswith=path).mock(return_value=httpx.Response(200, json=body))
        CONNECTORS[slug].search(client, "rate")
        CONNECTORS[slug].search(client, "rate")
        assert route.call_count == 1
        now[0] += lookup.CATALOGUE_TTL + 1
        CONNECTORS[slug].search(client, "rate")
        assert route.call_count == 2


def test_uis_check_uses_cached_definitions(client):
    with respx.mock:
        route = respx.get(f"{UIS}/definitions/indicators").mock(
            return_value=_ok("uis_definitions.json"))
        Uis().search(client, "completion")
        assert Uis().check(client, "CR.1")["ok"] is True
        assert route.call_count == 1


def test_cache_does_not_keep_http_errors(client):
    with respx.mock:
        route = respx.get(f"{UIS}/definitions/indicators").mock(side_effect=[
            httpx.Response(503), _ok("uis_definitions.json")])
        with pytest.raises(httpx.HTTPStatusError):
            Uis().search(client, "completion")
        assert Uis().search(client, "completion")
        assert route.call_count == 2


_WRONG_TYPE_CASES = [
    ("fred", "search", "gdp", FRED, [1, 2]),
    ("fred", "check", "UNRATE", FRED, [1, 2]),
    ("oecd", "search", "prices", OECD, [1, 2]),
    ("oecd", "check", "OECD.SDD.STES,DSD_STES@DF_CLI", OECD, [1, 2]),
    ("who-gho", "search", "life", WHO, [1, 2]),
    ("who-gho", "check", "WHOSIS_000001", WHO, [1, 2]),
    ("uis", "search", "literacy", UIS, {"a": 1}),
    ("uis", "check", "CR.1", UIS, {"a": 1}),
    ("owid", "search", "population", OWID, [1, 2]),
    ("owid", "check", "population", OWID, [1, 2]),
    ("unctad", "search", "trade", UNCTAD, {"a": 1}),
    ("unctad", "check", "US.GDPTotal", UNCTAD, {"a": 1}),
    ("worldbank-wdi", "search", "gdp", WB, [1, 2]),
    ("imf-weo", "search", "gdp", IMF, [1, 2]),
]


@pytest.mark.parametrize("kind", ["wrong_type", "html"])
@pytest.mark.parametrize("slug,method,arg,host,wrong", _WRONG_TYPE_CASES)
def test_wrong_body_raises_value_error(client, slug, method, arg, host, wrong, kind):
    from app.connectors.registry import CONNECTORS

    resp = (httpx.Response(200, json=wrong) if kind == "wrong_type" else
            httpx.Response(200, text="<html><body>maintenance</body></html>",
                           headers={"Content-Type": "text/html"}))
    with respx.mock:
        respx.get(url__startswith=host).mock(return_value=resp)
        with pytest.raises(ValueError):
            getattr(CONNECTORS[slug], method)(client, arg, key=FRED_KEY)


def test_catalogue_backstop_catches_attribute_errors(db_session, client, monkeypatch):
    from app.connectors.registry import CONNECTORS

    def bad(*a, **kw):
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(CONNECTORS["who-gho"], "search", bad, raising=False)
    monkeypatch.setattr(CONNECTORS["who-gho"], "check", bad, raising=False)
    assert catalogue.search_catalogue(db_session, client, "who-gho", "life") == {
        "error": "AttributeError"}
    got = catalogue.check_series(db_session, client, "who-gho", "WHOSIS_000001")
    assert got["ok"] is False and got["error"] == "AttributeError"


def test_words_strips_control_characters():
    assert lookup.words("life\x00expectancy\x07 at\tbirth\x1b") == [
        "life", "expectancy", "at", "birth"]
    assert lookup.words("\x00\x01") == []


def test_body_cap(client, monkeypatch):
    monkeypatch.setattr(lookup, "MAX_BODY", 1000)
    with respx.mock:
        respx.get(f"{UIS}/definitions/indicators").mock(
            return_value=httpx.Response(200, content=b"[" + b" " * 2000 + b"]"))
        with pytest.raises(lookup.ResponseTooLarge, match="larger than"):
            Uis().search(client, "x")


def test_fred_key_only_sent_to_fred_host(db_session, client, monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())
    cred = Credential(name="FRED", kind="query", param_name="api_key",
                      secret_enc=creds.encrypt(FRED_KEY))
    db_session.add(cred)
    db_session.flush()
    _source(db_session, "fred", credential_id=cred.id)
    _source(db_session, "who-gho", credential_id=cred.id)  # misconfigured: same key elsewhere
    with respx.mock:
        respx.get(f"{FRED}/series/search").mock(return_value=_ok("fred_series_search.json"))
        respx.get(f"{WHO}/Indicator").mock(return_value=_ok("who_search.json"))
        catalogue.search_catalogue(db_session, client, "fred", "monetary")
        catalogue.search_catalogue(db_session, client, "who-gho", "life expectancy")
        calls = list(respx.calls)
    assert len(calls) == 2
    for call in calls:
        req = call.request
        carries = FRED_KEY in str(req.url) or any(FRED_KEY in v for v in req.headers.values())
        assert carries == (req.url.host == "api.stlouisfed.org")


@respx.mock
def test_requests_use_20s_timeout_and_user_agent(client):
    route = respx.get(f"{WHO}/Indicator").mock(return_value=_ok("who_search.json"))
    WhoGho().search(client, "life")
    req = route.calls.last.request
    assert req.headers["User-Agent"] == "KPI-Monitor/1.0"
    assert req.extensions["timeout"] == {"connect": 20.0, "read": 20.0, "write": 20.0,
                                         "pool": 20.0}


# --- fix round 2 ------------------------------------------------------------------------------

@pytest.mark.parametrize("slug,path,good", [
    ("imf-weo", f"{IMF}/indicators", None),
    ("oecd", f"{OECD}/dataflow/all/all/latest", "oecd_dataflows.json"),
    ("worldbank-wdi", f"{WB}/sources/2/concepts/series/search/", "wdi_search.json"),
])
def test_wrong_shape_200_is_not_cached(client, slug, path, good):
    from app.connectors.registry import CONNECTORS

    body = _fx(good) if good else json.loads(
        (Path(__file__).parent / "fixtures/imf/indicators.json").read_text())
    with respx.mock:
        route = respx.get(url__startswith=path).mock(side_effect=[
            httpx.Response(200, json={"error": "rate limited"}),
            httpx.Response(200, json=body)])
        with pytest.raises(ValueError):
            CONNECTORS[slug].search(client, "gdp")
        CONNECTORS[slug].search(client, "gdp")
        assert route.call_count == 2


def test_cache_drops_expired_and_is_bounded(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(lookup, "clock", lambda: now[0])
    for i in range(3000):
        lookup.cached(("q", i), 600, lambda: i)
    assert len(lookup._cache) == lookup.MAX_CACHE_ENTRIES
    # the oldest went first: the newest are still served from the cache
    assert lookup.cached(("q", 2999), 600, lambda: "reloaded") == 2999
    assert lookup.cached(("q", 0), 600, lambda: "reloaded") == "reloaded"
    now[0] += 601
    lookup.cached("fresh", 600, lambda: 1)
    assert list(lookup._cache) == ["fresh"]


def test_wdi_no_match_xml_is_empty(client):
    xml = ('<?xml version="1.0" encoding="utf-8"?><wb:error xmlns:wb="http://www.worldbank.org">'
           '<wb:message id="160" key="Data not found.">The provided parameter value is not '
           'valid or data not found.</wb:message></wb:error>')
    with respx.mock:
        respx.get(url__startswith=f"{WB}/sources/2/concepts/series/search/").mock(
            return_value=httpx.Response(200, text=xml, headers={"Content-Type": "text/xml"}))
        assert WorldBankWDI().search(client, "qzxqzx") == []
