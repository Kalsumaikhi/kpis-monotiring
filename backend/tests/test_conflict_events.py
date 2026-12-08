"""UCDP GED and ACLED: event-level sources aggregated per country x month (spec §5.2).

The fixtures in fixtures/ucdp and fixtures/acled are built from the documented response
schemas and example responses (no key was available to record real ones); see the module
docstrings of app/connectors/ucdp_ged.py and app/connectors/acled.py.
"""

import gzip
import json
from pathlib import Path

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from app import credentials as creds
from app.connectors import acled as acled_mod
from app.connectors import ucdp_ged as ucdp_mod
from app.connectors.acled import Acled
from app.connectors.registry import CONNECTORS
from app.connectors.ucdp_ged import UcdpGed
from app.core import pipeline
from app.models import Credential, DataPoint, Source

FX = Path(__file__).parent / "fixtures"
UCDP_URL = f"https://ucdpapi.pcr.uu.se/api/gedevents/{ucdp_mod.DEFAULT_VERSION}"
PROBE_URL = "https://ucdpapi.pcr.uu.se/api/gedevents/27.1"
ACLED_URL = "https://acleddata.com/api/acled/read"
TOKEN_URL = "https://acleddata.com/oauth/token"


@pytest.fixture(autouse=True)
def small_ucdp_pages(monkeypatch):
    # The fixture pages say TotalCount 5 in 2 pages, i.e. a page size of 3.
    monkeypatch.setattr(ucdp_mod, "PAGE_SIZE", 3)


def _page(slug: str, n: int) -> dict:
    return json.loads((FX / slug / f"page{n}.json").read_text())


def _vals(result) -> dict:
    rows = list(result.rows)
    out = {(r.indicator, r.country, r.period): r.value for r in rows}
    assert len(out) == len(rows)  # one row per key
    assert {r.dataset for r in rows} <= {"UCDP-GED", "ACLED"}
    return out


def _mock_ucdp(pages=(1, 2), fail_page=None, status=500, probe=404, url=UCDP_URL):
    respx.get(PROBE_URL).mock(return_value=httpx.Response(probe, json={
        "TotalCount": 420000, "TotalPages": 420000, "Result": [{"id": 1}]}))

    def handler(request):
        n = int(request.url.params["page"])
        assert request.url.params["pagesize"] == str(ucdp_mod.PAGE_SIZE)
        assert request.headers["user-agent"] == "KPI-Monitor/1.0"
        if n == fail_page:
            return httpx.Response(status, text="error")
        if n not in pages:
            return httpx.Response(500, text="out of bounds")
        return httpx.Response(200, json=_page("ucdp", n))
    return respx.get(url).mock(side_effect=handler)


def _mock_acled(fail_cursor=None, status=500, pages=None):
    pages = pages or {"0": _page("acled", 1), "48213": _page("acled", 2)}

    def handler(request):
        p = request.url.params
        assert p["_format"] == "json" and p["with_total"] == "true"
        assert p["export_type"] == "dyadic"
        assert p["limit"] == str(acled_mod.PAGE_SIZE)
        assert p["fields"] == "event_id_cnty|event_date|event_type|country|fatalities"
        cur = p["cursor"]
        if cur == fail_cursor:
            return httpx.Response(status, json={"message": "error"})
        return httpx.Response(200, json=pages[cur])
    return respx.get(ACLED_URL).mock(side_effect=handler)


# --- UCDP: connector --------------------------------------------------------------------------

def test_ucdp_registered_and_keyed():
    c = CONNECTORS["ucdp-ged"]
    assert c.area == "military" and c.requires_key is True
    assert c.credential_hosts == ("ucdpapi.pcr.uu.se",)
    assert c.raw_suffix == ".jsonl.gz"
    assert "UCDP" in c.attribution and "CC BY 4.0" in c.attribution


@respx.mock
def test_ucdp_paginates_and_aggregates_per_country_month(tmp_path):
    route = _mock_ucdp()
    dest = tmp_path / "raw.jsonl.gz"
    UcdpGed().download(httpx.Client(), dest)
    assert sorted(int(c.request.url.params["page"]) for c in route.calls) == [1, 2]
    res = UcdpGed().parse(dest)
    assert res.complete is True
    assert res.vintage == f"GED version {ucdp_mod.DEFAULT_VERSION}"
    assert res.warnings == []
    v = _vals(res)
    yem = "Yemen (North Yemen)"
    assert v[("events", yem, "2010-09")] == 2
    assert v[("fatalities", yem, "2010-09")] == 7
    assert v[("events_state_based", yem, "2010-09")] == 1
    assert v[("fatalities_state_based", yem, "2010-09")] == 2
    assert v[("events_one_sided", yem, "2010-09")] == 1
    assert v[("fatalities_one_sided", yem, "2010-09")] == 5
    assert ("events_non_state", yem, "2010-09") not in v  # no events of that type: no row
    assert v[("events", yem, "2010-10")] == 1 and v[("fatalities", yem, "2010-10")] == 0
    assert v[("events_non_state", "Ukraine", "2014-08")] == 1
    assert v[("fatalities_non_state", "Ukraine", "2014-08")] == 3
    assert v[("fatalities", "Russia (Soviet Union)", "2014-08")] == 10
    assert len(v) == 18
    codes = {m.code for m in res.indicators}
    assert {"events", "fatalities", "events_state_based", "fatalities_one_sided"} <= codes


@respx.mock
def test_ucdp_page_failure_fails_download_and_leaves_no_raw(tmp_path):
    _mock_ucdp(fail_page=2)
    dest = tmp_path / "raw.jsonl.gz"
    with pytest.raises(RuntimeError) as e:
        UcdpGed().download(httpx.Client(), dest)
    assert "HTTP 500" in str(e.value) and "http" not in str(e.value).replace("HTTP", "")
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []  # temp files removed


@respx.mock
def test_ucdp_total_changing_mid_run_fails(tmp_path):
    p2 = _page("ucdp", 2)
    p2["TotalCount"] = 6
    respx.get(UCDP_URL).mock(side_effect=lambda r: httpx.Response(
        200, json=_page("ucdp", 1) if r.url.params["page"] == "1" else p2))
    with pytest.raises(ValueError, match="changed during the run"):
        UcdpGed().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
def test_ucdp_count_mismatch_fails(tmp_path):
    p1, p2 = _page("ucdp", 1), _page("ucdp", 2)
    p1["TotalCount"] = p2["TotalCount"] = 6
    respx.get(UCDP_URL).mock(side_effect=lambda r: httpx.Response(
        200, json=p1 if r.url.params["page"] == "1" else p2))
    with pytest.raises(ValueError, match="5 of 6 events"):
        UcdpGed().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
@pytest.mark.parametrize("body", ["<html>maintenance</html>", '{"TotalCount": 1}',
                                  '{"TotalCount": 5, "TotalPages": 2, "Result": []}'])
def test_ucdp_unexpected_page_fails(tmp_path, body):
    respx.get(UCDP_URL).mock(return_value=httpx.Response(200, text=body))
    with pytest.raises(ValueError):
        UcdpGed().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
def test_ucdp_parse_is_deterministic(tmp_path):
    _mock_ucdp()
    dest = tmp_path / "raw.jsonl.gz"
    UcdpGed().download(httpx.Client(), dest)
    a = list(UcdpGed().parse(dest).rows)
    b = list(UcdpGed().parse(dest).rows)
    assert a == b
    assert [(r.country, r.period, r.indicator) for r in a] == \
        sorted((r.country, r.period, r.indicator) for r in a)


def test_ucdp_truncated_raw_fails(tmp_path):
    raw = tmp_path / "raw.jsonl.gz"
    with gzip.open(raw, "wt", encoding="utf-8") as f:
        f.write(json.dumps({"format": "kpi-events/2", "source": "ucdp-ged",
                            "version": ucdp_mod.DEFAULT_VERSION, "total": 1}) + "\n")
        f.write(json.dumps([8, "Ukraine", "2014-08-03", 2, 3]) + "\n")  # no end line
    with pytest.raises(ValueError, match="truncated"):
        list(UcdpGed().parse(raw).rows)


# --- ACLED: connector -------------------------------------------------------------------------

def test_acled_registered_and_keyed():
    c = CONNECTORS["acled"]
    assert c.area == "military" and c.requires_key is True
    assert c.credential_hosts == ("acleddata.com",)
    assert "ACLED" in c.attribution


@respx.mock
def test_acled_cursor_pagination_and_aggregation(tmp_path):
    route = _mock_acled()
    dest = tmp_path / "raw.jsonl.gz"
    Acled().download(httpx.Client(), dest)
    assert [c.request.url.params["cursor"] for c in route.calls] == ["0", "48213"]
    res = Acled().parse(dest)
    assert res.complete is True
    v = _vals(res)
    assert v[("events", "Georgia", "2023-01")] == 1
    assert v[("events", "Georgia", "2023-02")] == 1
    assert v[("events_protests", "Georgia", "2023-02")] == 1
    assert v[("fatalities", "Georgia", "2023-02")] == 0
    assert v[("events", "Mexico", "2023-02")] == 3
    assert v[("fatalities", "Mexico", "2023-02")] == 3
    assert v[("events_violence_against_civilians", "Mexico", "2023-02")] == 2
    assert v[("fatalities_violence_against_civilians", "Mexico", "2023-02")] == 3
    assert v[("events_strategic_developments", "Mexico", "2023-02")] == 1
    assert ("events_battles", "Mexico", "2023-02") not in v
    assert len(v) == 14
    assert res.vintage.startswith("accessed 20")
    assert res.warnings == []


@respx.mock
def test_acled_page_failure_fails_download(tmp_path):
    _mock_acled(fail_cursor="48213")
    dest = tmp_path / "raw.jsonl.gz"
    with pytest.raises(RuntimeError, match="HTTP 500"):
        Acled().download(httpx.Client(), dest)
    assert list(tmp_path.iterdir()) == []


@respx.mock
def test_acled_short_total_fails(tmp_path):
    p1, p2 = _page("acled", 1), _page("acled", 2)
    p1["total_count"] = p2["total_count"] = 9
    _mock_acled(pages={"0": p1, "48213": p2})
    with pytest.raises(ValueError, match="5 of 9 events"):
        Acled().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
@pytest.mark.parametrize("change", [
    {"status": 403, "success": False}, {"data": "nope"}, {"next_cursor": 0},
])
def test_acled_unexpected_page_fails(tmp_path, change):
    p1 = {**_page("acled", 1), **change}
    _mock_acled(pages={"0": p1, "48213": _page("acled", 2)})
    with pytest.raises(ValueError):
        Acled().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
def test_acled_parse_is_deterministic(tmp_path):
    _mock_acled()
    dest = tmp_path / "raw.jsonl.gz"
    Acled().download(httpx.Client(), dest)
    assert list(Acled().parse(dest).rows) == list(Acled().parse(dest).rows)


# --- keys through the pipeline ----------------------------------------------------------------

SECRET = "pw-very-secret-1"
TOKEN = "tok-access-abc123"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())


def _source(db_session, slug):
    src = Source(slug=slug, name=slug, area="military", access="api")
    db_session.add(src)
    db_session.flush()
    return src


def _cred(db_session, **kw):
    row = Credential(name="K", secret_enc=creds.encrypt(SECRET), **kw)
    db_session.add(row)
    db_session.flush()
    return row


@respx.mock
@pytest.mark.parametrize("slug", ["ucdp-ged", "acled"])
def test_no_key_fails_with_needs_key_and_sends_nothing(db_session, session_factory, slug):
    _source(db_session, slug)
    route = respx.route().mock(return_value=httpx.Response(200))
    run = pipeline.run_source(session_factory, slug)
    assert run.status == "failed" and run.error == pipeline.NEEDS_KEY
    assert not route.called


@respx.mock
def test_ucdp_with_key_sends_header_and_baselines(db_session, session_factory):
    src = _source(db_session, "ucdp-ged")
    src.credential_id = _cred(db_session, kind="header", header_name="x-ucdp-access-token").id
    db_session.flush()
    route = _mock_ucdp()
    run = pipeline.run_source(session_factory, "ucdp-ged")
    assert run.status == "baseline", run.error
    assert {c.request.headers["x-ucdp-access-token"] for c in route.calls} == {SECRET}
    n = db_session.scalar(select(func.count()).select_from(DataPoint)
                          .where(DataPoint.source_id == src.id))
    assert n == 18


@respx.mock
@pytest.mark.parametrize("code", [401, 403])
def test_ucdp_401_is_key_rejected(db_session, session_factory, code):
    src = _source(db_session, "ucdp-ged")
    src.credential_id = _cred(db_session, kind="header", header_name="x-ucdp-access-token").id
    db_session.flush()
    respx.get(UCDP_URL).mock(return_value=httpx.Response(code, text="API token required."))
    run = pipeline.run_source(session_factory, "ucdp-ged")
    assert run.status == "failed"
    assert run.error == f"key rejected (HTTP {code})"


def _acled_key(db_session):
    src = _source(db_session, "acled")
    src.credential_id = _cred(db_session, kind="basic", username="me@example.org").id
    db_session.flush()
    return src


@respx.mock
def test_acled_exchanges_password_for_bearer_token(db_session, session_factory):
    src = _acled_key(db_session)
    token = respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={
        "token_type": "Bearer", "expires_in": 86400, "access_token": TOKEN,
        "refresh_token": "tok-refresh"}))
    data = _mock_acled()
    run = pipeline.run_source(session_factory, "acled")
    assert run.status == "baseline", run.error
    form = dict(x.split("=", 1) for x in token.calls[0].request.content.decode().split("&"))
    assert form == {"username": "me%40example.org", "password": SECRET, "grant_type": "password",
                    "client_id": "acled", "scope": "authenticated"}
    assert "authorization" not in token.calls[0].request.headers
    assert {c.request.headers["authorization"] for c in data.calls} == {f"Bearer {TOKEN}"}
    raw = gzip.decompress(Path(run.raw_path).read_bytes()).decode()
    assert TOKEN not in raw and SECRET not in raw
    db_session.refresh(src)
    assert db_session.get(Credential, src.credential_id).last_error is None


@respx.mock
@pytest.mark.parametrize("code", [400, 401])
def test_acled_wrong_password_is_key_rejected(db_session, session_factory, code):
    _acled_key(db_session)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(code, json={
        "error": "invalid_grant", "error_description": "The user credentials were incorrect."}))
    data = respx.get(ACLED_URL).mock(return_value=httpx.Response(200))
    run = pipeline.run_source(session_factory, "acled")
    assert run.status == "failed" and run.error == f"key rejected (HTTP {code})"
    assert not data.called


@respx.mock
@pytest.mark.parametrize("code", [401, 403])
def test_acled_data_401_is_key_rejected(db_session, session_factory, code):
    _acled_key(db_session)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": TOKEN}))
    _mock_acled(fail_cursor="0", status=code)
    run = pipeline.run_source(session_factory, "acled")
    assert run.status == "failed" and run.error == f"key rejected (HTTP {code})"
    assert TOKEN not in run.error


@respx.mock
def test_acled_needs_a_username_and_password_key(db_session, session_factory):
    src = _source(db_session, "acled")
    src.credential_id = _cred(db_session, kind="header", header_name="Authorization").id
    db_session.flush()
    route = respx.route().mock(return_value=httpx.Response(200))
    run = pipeline.run_source(session_factory, "acled")
    assert run.status == "failed"
    assert "username and password" in run.error and SECRET not in run.error
    assert not route.called


# --- fix round: paging, duplicates, totals, restrictions ----------------------------------------

@respx.mock
def test_ucdp_next_page_url_must_point_to_page_two(tmp_path):
    p1 = _page("ucdp", 1)
    p1["NextPageUrl"] = p1["NextPageUrl"].replace("page=2", "page=1")  # zero-based numbering
    respx.get(UCDP_URL).mock(return_value=httpx.Response(200, json=p1))
    with pytest.raises(ValueError, match="page numbering"):
        UcdpGed().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
def test_ucdp_server_page_size_cap_fails_after_page_one(tmp_path):
    p1 = _page("ucdp", 1)
    p1["TotalPages"] = 5  # the server used a smaller page size than asked for
    route = respx.get(UCDP_URL).mock(return_value=httpx.Response(200, json=p1))
    with pytest.raises(ValueError, match="page size"):
        UcdpGed().download(httpx.Client(), tmp_path / "raw.jsonl.gz")
    assert route.call_count == 1


@respx.mock
def test_ucdp_repeated_event_fails_parse(tmp_path):
    p2 = _page("ucdp", 2)
    p2["Result"][1]["id"] = p2["Result"][0]["id"] = 4  # page 1 has event 4 too
    respx.get(PROBE_URL).mock(return_value=httpx.Response(404))
    respx.get(UCDP_URL).mock(side_effect=lambda r: httpx.Response(
        200, json=_page("ucdp", 1) if r.url.params["page"] == "1" else p2))
    dest = tmp_path / "raw.jsonl.gz"
    UcdpGed().download(httpx.Client(), dest)
    with pytest.raises(ValueError, match="duplicate"):
        UcdpGed().parse(dest)


@respx.mock
def test_acled_repeated_event_fails_parse(tmp_path):
    p2 = _page("acled", 2)
    p2["data"][0]["event_id_cnty"] = "GEO3999"
    _mock_acled(pages={"0": _page("acled", 1), "48213": p2})
    dest = tmp_path / "raw.jsonl.gz"
    Acled().download(httpx.Client(), dest)
    with pytest.raises(ValueError, match="duplicate"):
        Acled().parse(dest)


@respx.mock
def test_acled_without_total_fails(tmp_path):
    p1, p2 = _page("acled", 1), _page("acled", 2)
    del p1["total_count"], p2["total_count"]
    _mock_acled(pages={"0": p1, "48213": p2})
    with pytest.raises(ValueError, match=r"no total \(format change\?\)"):
        Acled().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
def test_acled_page_count_must_match_rows(tmp_path):
    p1 = _page("acled", 1)
    p1["count"] = 2
    _mock_acled(pages={"0": p1, "48213": _page("acled", 2)})
    with pytest.raises(ValueError, match="count"):
        Acled().download(httpx.Client(), tmp_path / "raw.jsonl.gz")


@respx.mock
def test_acled_data_restrictions_warn(tmp_path):
    p1 = {**_page("acled", 1), "data_query_restrictions": {"date_recency": {"months": 12}}}
    _mock_acled(pages={"0": p1, "48213": _page("acled", 2)})
    dest = tmp_path / "raw.jsonl.gz"
    Acled().download(httpx.Client(), dest)
    res = Acled().parse(dest)
    assert res.complete is True
    assert res.warnings == ["ACLED restricts this account's data (date_recency)"]


@respx.mock
def test_acled_token_403_names_consent(db_session, session_factory):
    _acled_key(db_session)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(403, json={"message": "Consent"}))
    run = pipeline.run_source(session_factory, "acled")
    assert run.status == "failed"
    assert run.error == "ACLED account needs consent or API access (HTTP 403)"


# --- fix round: UCDP version ----------------------------------------------------------------------

@respx.mock
def test_ucdp_newer_version_warns_without_incomplete(tmp_path):
    _mock_ucdp(probe=200)
    dest = tmp_path / "raw.jsonl.gz"
    UcdpGed().download(httpx.Client(), dest)
    res = UcdpGed().parse(dest)
    assert res.complete is True
    assert res.warnings == ["UCDP GED 27.1 is available; switch in Settings"]


@respx.mock
@pytest.mark.parametrize("probe", [404, 500])
def test_ucdp_probe_failure_is_ignored(tmp_path, probe):
    _mock_ucdp(probe=probe)
    dest = tmp_path / "raw.jsonl.gz"
    UcdpGed().download(httpx.Client(), dest)
    assert UcdpGed().parse(dest).warnings == []


@respx.mock
def test_ucdp_config_version_is_used(tmp_path):
    old = "https://ucdpapi.pcr.uu.se/api/gedevents/25.1"
    route = _mock_ucdp(url=old)
    respx.get("https://ucdpapi.pcr.uu.se/api/gedevents/26.1").mock(
        return_value=httpx.Response(404))
    dest = tmp_path / "raw.jsonl.gz"
    UcdpGed().download(httpx.Client(), dest, config={"version": "25.1"})
    assert route.call_count == 2
    assert UcdpGed().parse(dest).vintage == "GED version 25.1"


@pytest.mark.parametrize("bad", ["26", "26.1.1", "x.1", "26.1/../x", 26.1])
def test_ucdp_bad_config_version_fails(tmp_path, bad):
    with pytest.raises(ValueError, match="version"):
        UcdpGed().download(httpx.Client(), tmp_path / "raw.jsonl.gz", config={"version": bad})


@respx.mock
def test_pipeline_passes_config_version(db_session, session_factory):
    src = _source(db_session, "ucdp-ged")
    src.credential_id = _cred(db_session, kind="header", header_name="x-ucdp-access-token").id
    src.config = {"version": "25.1"}
    db_session.flush()
    route = _mock_ucdp(url="https://ucdpapi.pcr.uu.se/api/gedevents/25.1")
    respx.get("https://ucdpapi.pcr.uu.se/api/gedevents/26.1").mock(
        return_value=httpx.Response(404))
    run = pipeline.run_source(session_factory, "ucdp-ged")
    assert run.status == "baseline", run.error
    assert route.called and run.vintage == "GED version 25.1"


# --- fix round: the pipeline's key exchange hook ---------------------------------------------------

class Exchanging:
    slug = "exch"
    name = "Exch"
    area = "test"
    access = "api"
    raw_suffix = ".json"
    requires_key = True
    credential_hosts = ("api.example.com",)

    def __init__(self):
        self.exchange = lambda client, cred: _bearer(cred)
        self.download_error = None
        self.warnings = []

    def exchange_key(self, client, cred):
        return self.exchange(client, cred)

    def download(self, client, dest):
        client.get("https://api.example.com/data")
        if self.download_error:
            raise RuntimeError(self.download_error)
        dest.write_text("raw")

    def parse(self, raw):
        from app.connectors.base import IndicatorMeta, ParseResult
        from app.core.canonical import RawRow
        return ParseResult(rows=[RawRow("d", "i", "AT", "2025", 1)], complete=True,
                           indicators=[IndicatorMeta("i", "I")], warnings=list(self.warnings))


def _bearer(cred, kind="header"):
    return creds.Credential(id=cred.id, name=cred.name, kind=kind, header_name="Authorization",
                            prefix="Bearer", param_name=None, username=None, secret=TOKEN)


@pytest.fixture
def exch(db_session, session_factory, monkeypatch):
    from app.connectors import registry
    src = _source(db_session, "exch")
    src.credential_id = _cred(db_session, kind="basic", username="u").id
    db_session.flush()
    conn = Exchanging()
    monkeypatch.setitem(registry.CONNECTORS, "exch", conn)
    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    return conn, session_factory


@respx.mock
def test_exchanged_token_is_redacted_from_run_error(exch):
    conn, sf = exch
    conn.download_error = f"server said: bad token {TOKEN}"
    run = pipeline.run_source(sf, "exch")
    assert run.status == "failed"
    assert TOKEN not in run.error and "server said" in run.error


@respx.mock
def test_exchanged_token_is_redacted_from_warnings(exch):
    conn, sf = exch
    conn.warnings = [f"note {TOKEN}"]
    run = pipeline.run_source(sf, "exch")
    assert run.status == "baseline", run.error
    assert TOKEN not in run.error and "note" in run.error


@respx.mock
@pytest.mark.parametrize("url", ["https://evil.example.org/token", "http://api.example.com/token"])
def test_exchange_client_refuses_other_hosts(exch, url):
    conn, sf = exch
    route = respx.post(url).mock(return_value=httpx.Response(200))

    def exchange(client, cred):
        client.post(url, data={"password": cred.secret})
        return _bearer(cred)
    conn.exchange = exchange
    run = pipeline.run_source(sf, "exch")
    assert run.status == "failed" and "key exchange" in run.error
    assert not route.called


@respx.mock
def test_exchange_client_allows_declared_host(exch):
    conn, sf = exch
    route = respx.post("https://api.example.com/token").mock(return_value=httpx.Response(200))

    def exchange(client, cred):
        client.post("https://api.example.com/token")
        return _bearer(cred)
    conn.exchange = exchange
    assert pipeline.run_source(sf, "exch").status == "baseline"
    assert route.called


@respx.mock
@pytest.mark.parametrize("bad", ["login", None])
def test_exchange_must_return_a_sendable_key(exch, bad):
    conn, sf = exch
    conn.exchange = (lambda client, cred: _bearer(cred, kind="login")) if bad else \
        (lambda client, cred: "a token string")
    run = pipeline.run_source(sf, "exch")
    assert run.status == "failed" and "key exchange" in run.error


@respx.mock
def test_exchange_other_errors_are_wrapped(exch):
    conn, sf = exch

    def exchange(client, cred):
        raise ValueError(f"cannot parse {SECRET}")
    conn.exchange = exchange
    run = pipeline.run_source(sf, "exch")
    assert run.status == "failed"
    assert run.error == "RuntimeError: key exchange failed (ValueError)"


# --- fix round: attribution with the access date, default schedules ---------------------------------

def test_attribution_carries_latest_vintage(db_session):
    from app.api.routes_kpis import attribution_for
    from app.models import Run
    src = _source(db_session, "acled")
    assert attribution_for("acled", db_session) == CONNECTORS["acled"].attribution
    for status, vintage in (("baseline", "accessed 2026-11-20"), ("ok", "accessed 2026-11-27"),
                            ("failed", None)):
        db_session.add(Run(source_id=src.id, status=status, vintage=vintage))
        db_session.flush()
    assert attribution_for("acled", db_session) == \
        f"{CONNECTORS['acled'].attribution} (accessed 2026-11-27)"
    # a source without the flag keeps its static line
    assert attribution_for("worldbank-wdi", db_session) == CONNECTORS["worldbank-wdi"].attribution


def test_sync_sources_applies_default_cron_on_insert_only(db_session):
    from app.connectors import registry
    db_session.query(Source).filter(Source.slug.in_(["ucdp-ged", "acled"])).delete()
    db_session.flush()
    registry.sync_sources(db_session)
    crons = dict(db_session.execute(select(Source.slug, Source.cron)).all())
    assert crons["ucdp-ged"] == "23 4 2 * *" and crons["acled"] == "37 4 * * 3"
    db_session.query(Source).filter(Source.slug == "acled").update({"cron": "1 1 * * *"})
    db_session.flush()
    registry.sync_sources(db_session)
    assert db_session.scalar(select(Source.cron).where(Source.slug == "acled")) == "1 1 * * *"


# --- fix round: the UCDP version setting (PATCH /api/sources/ucdp-ged) ----------------------------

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


def test_patch_ucdp_version(db_session, api):
    src = _source(db_session, "ucdp-ged")
    src.config = {"other": 1}
    db_session.flush()
    by = {s["slug"]: s for s in api.get("/api/sources").json()}
    assert by["ucdp-ged"]["version"] == "26.1" and by["ucdp-ged"]["default_version"] == "26.1"
    r = api.patch("/api/sources/ucdp-ged", json={"version": "27.1"})
    assert r.status_code == 200 and r.json()["version"] == "27.1"
    db_session.refresh(src)
    assert src.config == {"other": 1, "version": "27.1"}
    r = api.patch("/api/sources/ucdp-ged", json={"version": None})
    assert r.status_code == 200 and r.json()["version"] == "26.1"
    db_session.refresh(src)
    assert src.config == {"other": 1}


def test_patch_ucdp_version_makes_next_run_a_baseline(db_session, api):
    src = _source(db_session, "ucdp-ged")
    db_session.flush()
    assert not src.needs_baseline
    assert api.patch("/api/sources/ucdp-ged", json={"version": "27.1"}).status_code == 200
    db_session.refresh(src)
    assert src.needs_baseline is True and src.needs_baseline_at is not None
    src.needs_baseline = False
    db_session.flush()
    # the same version again changes nothing
    assert api.patch("/api/sources/ucdp-ged", json={"version": "27.1"}).status_code == 200
    db_session.refresh(src)
    assert src.needs_baseline is False


@pytest.mark.parametrize("bad", ["27", "27.1.1", "../x", "", 27.1])
def test_patch_ucdp_version_validated(db_session, api, bad):
    _source(db_session, "ucdp-ged")
    assert api.patch("/api/sources/ucdp-ged", json={"version": bad}).status_code == 422


def test_patch_version_rejected_for_other_sources(db_session, api):
    _source(db_session, "acled")
    r = api.patch("/api/sources/acled", json={"version": "1.1"})
    assert r.status_code == 422
    by = {s["slug"]: s for s in api.get("/api/sources").json()}
    assert by["acled"]["version"] is None


def test_patch_ucdp_version_409_while_running(db_session, api, held_lock):
    src = _source(db_session, "ucdp-ged")
    db_session.commit()
    held_lock(src.id)
    r = api.patch("/api/sources/ucdp-ged", json={"version": "27.1"})
    assert r.status_code == 409


# --- fix round 2: the version probe never judges the key -------------------------------------------

@respx.mock
@pytest.mark.parametrize("code", [401, 403])
def test_ucdp_probe_401_does_not_reject_the_key(db_session, session_factory, code):
    src = _source(db_session, "ucdp-ged")
    src.credential_id = _cred(db_session, kind="header", header_name="x-ucdp-access-token").id
    db_session.flush()
    _mock_ucdp(probe=code)
    run = pipeline.run_source(session_factory, "ucdp-ged")
    assert run.status == "baseline", run.error
    assert run.error is None  # no warning
    probe = [c for c in respx.calls if str(c.request.url).startswith(PROBE_URL)]
    assert probe and probe[0].request.headers["x-ucdp-access-token"] == SECRET  # still keyed
    db_session.expire_all()
    assert db_session.get(Credential, src.credential_id).last_error is None


@respx.mock
def test_ucdp_data_page_401_still_rejects_the_key(db_session, session_factory):
    src = _source(db_session, "ucdp-ged")
    src.credential_id = _cred(db_session, kind="header", header_name="x-ucdp-access-token").id
    db_session.flush()
    _mock_ucdp(fail_page=2, status=401, probe=401)
    run = pipeline.run_source(session_factory, "ucdp-ged")
    assert run.status == "failed" and run.error == "key rejected (HTTP 401)"


# --- final wave: the version probe does not follow redirects --------------------------------------

@respx.mock
def test_ucdp_probe_does_not_follow_redirects(tmp_path):
    _mock_ucdp()
    respx.get(PROBE_URL).mock(return_value=httpx.Response(
        302, headers={"location": "https://elsewhere.example.com/x"}))
    other = respx.get("https://elsewhere.example.com/x").mock(return_value=httpx.Response(
        200, json={"TotalCount": 5, "Result": []}))
    dest = tmp_path / "raw.jsonl.gz"
    with httpx.Client(follow_redirects=True) as client:
        UcdpGed().download(client, dest)
    assert not other.called
    assert UcdpGed().parse(dest).warnings == []
