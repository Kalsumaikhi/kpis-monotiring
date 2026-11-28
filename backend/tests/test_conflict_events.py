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
UCDP_URL = f"https://ucdpapi.pcr.uu.se/api/gedevents/{ucdp_mod.VERSION}"
ACLED_URL = "https://acleddata.com/api/acled/read"
TOKEN_URL = "https://acleddata.com/oauth/token"


def _page(slug: str, n: int) -> dict:
    return json.loads((FX / slug / f"page{n}.json").read_text())


def _vals(result) -> dict:
    rows = list(result.rows)
    out = {(r.indicator, r.country, r.period): r.value for r in rows}
    assert len(out) == len(rows)  # one row per key
    assert {r.dataset for r in rows} <= {"UCDP-GED", "ACLED"}
    return out


def _mock_ucdp(pages=(1, 2), fail_page=None, status=500):
    def handler(request):
        n = int(request.url.params["page"])
        assert request.url.params["pagesize"] == str(ucdp_mod.PAGE_SIZE)
        assert request.headers["user-agent"] == "KPI-Monitor/1.0"
        if n == fail_page:
            return httpx.Response(status, text="error")
        if n not in pages:
            return httpx.Response(500, text="out of bounds")
        return httpx.Response(200, json=_page("ucdp", n))
    return respx.get(UCDP_URL).mock(side_effect=handler)


def _mock_acled(fail_cursor=None, status=500, pages=None):
    pages = pages or {"0": _page("acled", 1), "48213": _page("acled", 2)}

    def handler(request):
        p = request.url.params
        assert p["_format"] == "json" and p["with_total"] == "true"
        assert p["limit"] == str(acled_mod.PAGE_SIZE)
        assert p["fields"] == "event_date|event_type|country|fatalities"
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
    assert res.vintage == f"UCDP GED {ucdp_mod.VERSION}"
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
        f.write(json.dumps({"format": "kpi-events/1", "source": "ucdp-ged",
                            "version": ucdp_mod.VERSION, "total": 1}) + "\n")
        f.write(json.dumps(["Ukraine", "2014-08-03", 2, 3]) + "\n")  # no end line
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
    assert res.vintage.startswith("ACLED, accessed ")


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
