import json
from pathlib import Path

import httpx
import pytest
import respx
from cryptography.fernet import Fernet

from app import credentials as creds
from app.connectors import curated, registry
from app.connectors.fred import Fred
from app.connectors.registry import CONNECTORS
from app.core import pipeline
from app.models import Credential, Source

FX = Path(__file__).parent / "fixtures" / "fred"
SERIES_URL = "https://api.stlouisfed.org/fred/series"
OBS_URL = "https://api.stlouisfed.org/fred/series/observations"
SECRET = "abcdef0123456789abcdef0123456789"
THREE = ["GDPC1", "UNRATE", "MKTGDPCNA646NWDB"]


def _fx(name: str) -> dict:
    return json.loads((FX / name).read_text())


def _mock_series(sid: str) -> None:
    respx.get(SERIES_URL, params={"series_id": sid}).mock(
        return_value=httpx.Response(200, json=_fx(f"series_{sid}.json")))
    respx.get(OBS_URL, params={"series_id": sid}).mock(
        return_value=httpx.Response(200, json=_fx(f"obs_{sid}.json")))


def _mock_unknown(sid: str) -> None:
    for url in (SERIES_URL, OBS_URL):
        respx.get(url, params={"series_id": sid}).mock(
            return_value=httpx.Response(400, json=_fx("error_no_series.json")))


@pytest.fixture
def fred(monkeypatch):
    c = Fred()
    monkeypatch.setattr(c, "PAUSE", 0)
    return c


def _download(c, tmp_path, series) -> Path:
    dest = tmp_path / "raw.json"
    with httpx.Client() as client:
        c.download(client, dest, series=series)
    return dest


def _get(rows, sid, period):
    hit = [r for r in rows if (r.dataset, r.period) == (sid, period)]
    assert len(hit) <= 1
    return hit[0] if hit else None


def test_registered_keyed_and_curated():
    c = CONNECTORS["fred"]
    assert c.requires_key is True
    assert c.credential_hosts == ("api.stlouisfed.org",)
    assert c.area == "economic" and c.raw_suffix == ".json"
    assert curated.supports_series(c)
    assert 25 <= len(c.DEFAULT_SERIES) <= 40
    assert curated.validate_series(list(c.DEFAULT_SERIES)) == list(c.DEFAULT_SERIES)
    assert "FRED" in c.attribution


def test_default_series_have_iso3_countries():
    c = Fred()
    for sid in c.DEFAULT_SERIES:
        country = c.country_for(sid, "")
        assert len(country) == 3 and country.isupper(), sid


@respx.mock
def test_download_and_parse(fred, tmp_path):
    for sid in THREE:
        _mock_series(sid)
    raw = _download(fred, tmp_path, THREE)
    text = raw.read_text()
    assert "stlouisfed" not in text and "api_key" not in text
    res = fred.parse(raw)
    rows = list(res.rows)
    assert res.complete is True and res.warnings == []
    assert {r.dataset for r in rows} == set(THREE)
    assert all(r.indicator == r.dataset for r in rows)
    gdp = _get(rows, "GDPC1", "2026-Q3")
    assert gdp.country == "USA" and gdp.value == "24665.201"
    assert _get(rows, "UNRATE", "2026-10").value == "4.1"
    assert _get(rows, "UNRATE", "2025-10") is None  # "." is FRED's missing marker
    assert _get(rows, "MKTGDPCNA646NWDB", "2025").country == "CHN"
    metas = {i.code: i for i in res.indicators}
    assert metas["GDPC1"].name == "Real Gross Domestic Product"
    assert metas["GDPC1"].unit == "Billions of Chained 2017 Dollars"
    assert res.vintage == "FRED (latest update 2026-11-25)"


@respx.mock
def test_requests_send_ids_as_params_and_user_agent(fred, tmp_path):
    sid = "A&B C/D"
    route = respx.get(SERIES_URL).mock(return_value=httpx.Response(
        400, json=_fx("error_no_series.json")))
    _mock_series("GDPC1")
    _download(fred, tmp_path, [sid, "GDPC1"])
    req = route.calls[0].request
    assert req.url.params.get_list("series_id") == [sid]
    assert req.url.params["file_type"] == "json"
    assert req.headers["user-agent"] == "KPI-Monitor/1.0"


def test_parse_is_deterministic():
    raw = FX / "raw_sample.json"
    a = list(Fred().parse(raw).rows)
    b = list(Fred().parse(raw).rows)
    assert a == b and len(a) == 10
    assert (a[0].dataset, a[0].period, a[0].value) == ("GDPC1", "2025-Q4", "24125.479")


@respx.mock
def test_unknown_series_is_a_series_failure(fred, tmp_path):
    _mock_series("GDPC1")
    _mock_unknown("NOPE")
    res = fred.parse(_download(fred, tmp_path, ["GDPC1", "NOPE"]))
    assert res.complete is False
    assert res.warnings[0] == "incomplete: 1 of 2 series failed: NOPE (unknown id)"
    assert {r.dataset for r in res.rows} == {"GDPC1"}


@respx.mock
def test_series_with_no_observations_is_a_failure(fred, tmp_path):
    _mock_series("GDPC1")
    respx.get(SERIES_URL, params={"series_id": "EMPTY"}).mock(
        return_value=httpx.Response(200, json=_fx("series_UNRATE.json")))
    empty = _fx("obs_UNRATE.json") | {"count": 0, "observations": []}
    respx.get(OBS_URL, params={"series_id": "EMPTY"}).mock(
        return_value=httpx.Response(200, json=empty))
    res = fred.parse(_download(fred, tmp_path, ["GDPC1", "EMPTY"]))
    assert res.complete is False
    assert "EMPTY (no observations)" in res.warnings[0]


@respx.mock
def test_only_missing_values_is_a_failure(fred, tmp_path):
    _mock_series("GDPC1")
    respx.get(SERIES_URL, params={"series_id": "DOTS"}).mock(
        return_value=httpx.Response(200, json=_fx("series_UNRATE.json")))
    dots = _fx("obs_UNRATE.json")
    for o in dots["observations"]:
        o["value"] = "."
    respx.get(OBS_URL, params={"series_id": "DOTS"}).mock(
        return_value=httpx.Response(200, json=dots))
    res = fred.parse(_download(fred, tmp_path, ["GDPC1", "DOTS"]))
    assert res.complete is False and "DOTS (no observations)" in res.warnings[0]


@respx.mock
def test_all_series_failed_fails_the_run(fred, tmp_path):
    _mock_unknown("NOPE")
    raw = _download(fred, tmp_path, ["NOPE"])
    with pytest.raises(curated.AllSeriesFailed):
        fred.parse(raw)


def test_series_missing_from_raw_file_is_a_failure(tmp_path):
    raw = json.loads((FX / "raw_sample.json").read_text())
    raw["series"].append("LOST")
    p = tmp_path / "raw.json"
    p.write_text(json.dumps(raw))
    res = Fred().parse(p)
    assert res.complete is False and "LOST (missing from raw file)" in res.warnings[0]


@respx.mock
def test_html_200_is_a_clear_error(fred, tmp_path):
    respx.get(SERIES_URL).mock(return_value=httpx.Response(
        200, text="<!DOCTYPE html><html><body>Maintenance</body></html>",
        headers={"content-type": "text/html"}))
    with pytest.raises(ValueError) as e:
        _download(fred, tmp_path, ["GDPC1"])
    assert str(e.value) == "FRED answered HTTP 200 with something that is not JSON"


def test_parse_rejects_a_non_fred_raw_file(tmp_path):
    p = tmp_path / "raw.json"
    p.write_text("<html>nope</html>")
    with pytest.raises(ValueError, match="not a FRED raw file"):
        Fred().parse(p)
    p.write_text(json.dumps({"series": ["X"]}))
    with pytest.raises(ValueError, match="not a FRED raw file"):
        Fred().parse(p)


@respx.mock
def test_pagination_follows_offset(fred, tmp_path, monkeypatch):
    monkeypatch.setattr(fred, "LIMIT", 2)
    respx.get(SERIES_URL, params={"series_id": "GDPC1"}).mock(
        return_value=httpx.Response(200, json=_fx("series_GDPC1.json")))
    full = _fx("obs_GDPC1.json")["observations"]
    page1 = _fx("obs_GDPC1.json") | {"count": 4, "offset": 0, "limit": 2, "observations": full[:2]}
    page2 = _fx("obs_GDPC1.json") | {"count": 4, "offset": 2, "limit": 2, "observations": full[2:]}
    r1 = respx.get(OBS_URL, params={"series_id": "GDPC1", "offset": "0", "limit": "2"}).mock(
        return_value=httpx.Response(200, json=page1))
    r2 = respx.get(OBS_URL, params={"series_id": "GDPC1", "offset": "2", "limit": "2"}).mock(
        return_value=httpx.Response(200, json=page2))
    res = fred.parse(_download(fred, tmp_path, ["GDPC1"]))
    assert r1.called and r2.called
    assert len(list(res.rows)) == 4 and res.complete is True


@respx.mock
def test_pagination_failure_midway_fails_the_download(fred, tmp_path, monkeypatch):
    monkeypatch.setattr(fred, "LIMIT", 2)
    respx.get(SERIES_URL, params={"series_id": "GDPC1"}).mock(
        return_value=httpx.Response(200, json=_fx("series_GDPC1.json")))
    full = _fx("obs_GDPC1.json")["observations"]
    page1 = _fx("obs_GDPC1.json") | {"count": 4, "offset": 0, "limit": 2, "observations": full[:2]}
    respx.get(OBS_URL, params={"series_id": "GDPC1", "offset": "0"}).mock(
        return_value=httpx.Response(200, json=page1))
    respx.get(OBS_URL, params={"series_id": "GDPC1", "offset": "2"}).mock(
        return_value=httpx.Response(500, text="oops"))
    with pytest.raises(RuntimeError, match=r"^FRED HTTP 500$"):
        _download(fred, tmp_path, ["GDPC1"])


@respx.mock
def test_pagination_short_page_fails_the_download(fred, tmp_path, monkeypatch):
    respx.get(SERIES_URL, params={"series_id": "GDPC1"}).mock(
        return_value=httpx.Response(200, json=_fx("series_GDPC1.json")))
    short = _fx("obs_GDPC1.json") | {"count": 10}  # claims 10, sends 4, then nothing
    respx.get(OBS_URL, params={"series_id": "GDPC1", "offset": "0"}).mock(
        return_value=httpx.Response(200, json=short))
    respx.get(OBS_URL, params={"series_id": "GDPC1", "offset": "4"}).mock(
        return_value=httpx.Response(200, json=short | {"observations": []}))
    with pytest.raises(ValueError, match="FRED stopped paging"):
        _download(fred, tmp_path, ["GDPC1"])


@respx.mock
def test_network_error_text_is_not_leaked(fred, tmp_path):
    respx.get(SERIES_URL).mock(side_effect=httpx.ConnectError(
        f"failed {SERIES_URL}?api_key={SECRET}"))
    with pytest.raises(RuntimeError) as e:
        _download(fred, tmp_path, ["GDPC1"])
    assert str(e.value) == "FRED request failed (ConnectError)"
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_country_from_title_for_other_series():
    c = Fred()
    assert c.country_for("XYZ123", "Real GDP for Norway") == "Norway"
    assert c.country_for("XYZ123", "Something national") == ""
    assert c.country_for("FPCPITOTLZGNOR", "") == "NOR"
    assert c.country_for("LRHUTTTTNOM156S", "") == "NOR"


# --- through the pipeline --------------------------------------------------------------------

@pytest.fixture
def piped(db_session, session_factory, monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())
    src = Source(slug="fred", name="FRED", area="economic", access="api",
                 config={"series": ["GDPC1", "UNRATE"]})
    db_session.add(src)
    db_session.flush()
    conn = Fred()
    conn.PAUSE = 0
    monkeypatch.setitem(registry.CONNECTORS, "fred", conn)
    return src, session_factory


def _key(db_session):
    row = Credential(name="FRED", kind="query", param_name="api_key",
                     secret_enc=creds.encrypt(SECRET))
    db_session.add(row)
    db_session.flush()
    return row


@respx.mock
def test_pipeline_without_key_needs_key(piped):
    src, sf = piped
    route = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200))
    run = pipeline.run_source(sf, "fred")
    assert run.status == "failed" and run.error == pipeline.NEEDS_KEY
    assert not route.called


@respx.mock
def test_pipeline_with_key_fetches_the_edited_list(piped, db_session):
    src, sf = piped
    src.credential_id = _key(db_session).id
    db_session.flush()
    for sid in ("GDPC1", "UNRATE"):
        _mock_series(sid)
    other = respx.get(OBS_URL, params={"series_id": "MKTGDPCNA646NWDB"}).mock(
        return_value=httpx.Response(200))
    run = pipeline.run_source(sf, "fred")
    assert run.status == "baseline", run.error
    assert run.keyed is True and not other.called
    assert all(c.request.url.params["api_key"] == SECRET for c in respx.calls)
    raw = Path(run.raw_path).read_text()
    assert SECRET not in raw and "api_key" not in raw


@respx.mock
@pytest.mark.parametrize("code", [401, 403])
def test_pipeline_401_403_is_key_rejected(piped, db_session, code):
    src, sf = piped
    src.credential_id = _key(db_session).id
    db_session.flush()
    respx.get(url__regex=r".*").mock(return_value=httpx.Response(code, text="no"))
    run = pipeline.run_source(sf, "fred")
    assert run.status == "failed" and run.error == f"key rejected (HTTP {code})"


@respx.mock
def test_pipeline_unregistered_key_400_is_key_rejected(piped, db_session):
    src, sf = piped
    cred = _key(db_session)
    src.credential_id = cred.id
    db_session.flush()
    respx.get(url__regex=r".*").mock(return_value=httpx.Response(
        400, json=_fx("error_bad_key.json")))
    run = pipeline.run_source(sf, "fred")
    assert run.status == "failed" and run.error == "key rejected (HTTP 400)"
    db_session.refresh(cred)
    assert cred.last_error == "key rejected (HTTP 400)"


@respx.mock
def test_pipeline_unknown_series_is_incomplete(piped, db_session):
    src, sf = piped
    src.credential_id = _key(db_session).id
    src.config = {"series": ["GDPC1", "NOPE"]}
    db_session.flush()
    _mock_series("GDPC1")
    _mock_unknown("NOPE")
    run = pipeline.run_source(sf, "fred")
    assert run.status == "baseline", run.error
    assert "incomplete: 1 of 2 series failed: NOPE (unknown id)" in run.error


# --- final wave: 429 -----------------------------------------------------------------------

@respx.mock
def test_429_backs_off_once_honouring_retry_after_then_succeeds(fred, tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr("app.connectors.fred.time.sleep", waits.append)
    respx.get(SERIES_URL, params={"series_id": "UNRATE"}).mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(200, json=_fx("series_UNRATE.json"))])
    respx.get(OBS_URL, params={"series_id": "UNRATE"}).mock(
        return_value=httpx.Response(200, json=_fx("obs_UNRATE.json")))
    res = fred.parse(_download(fred, tmp_path, ["UNRATE"]))
    assert res.complete is True and waits == [7.0]


@respx.mock
def test_429_twice_fails_that_series_and_caps_the_wait(fred, tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr("app.connectors.fred.time.sleep", waits.append)
    respx.get(SERIES_URL, params={"series_id": "GDPC1"}).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "3600"}))
    _mock_series("UNRATE")
    res = fred.parse(_download(fred, tmp_path, ["GDPC1", "UNRATE"]))
    assert res.complete is False
    assert res.warnings[0].startswith("incomplete: 1 of 2 series failed: GDPC1 (HTTP 429)")
    assert waits == [30.0]
