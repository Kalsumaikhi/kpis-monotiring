import gzip
import json
from pathlib import Path

import httpx
import pytest
import respx

from app.connectors import curated
from app.connectors.registry import CONNECTORS
from app.connectors.uis import Uis

FX = Path(__file__).parent / "fixtures" / "uis"
API = "https://api.uis.unesco.org/api/public"
DATA = f"{API}/data/indicators"
VERSION = "20261125-0771d5ca"


def _fx(name: str) -> dict:
    return json.loads((FX / name).read_text())


def _mock_version():
    return respx.get(f"{API}/versions/default").mock(
        return_value=httpx.Response(200, json=_fx("versions_default.json")))


def _mock(sid: str, body: dict | None = None, status: int = 200):
    return respx.get(DATA, params={"indicator": sid}).mock(
        return_value=httpx.Response(status, json=body if body is not None else _fx(f"{sid}.json")))


def _download(series, tmp_path) -> Path:
    dest = tmp_path / "raw.json.gz"
    with httpx.Client() as client:
        Uis().download(client, dest, series=series)
    return dest


def _get(rows, sid, country, period):
    hit = [r for r in rows if (r.dataset, r.country, r.period) == (sid, country, period)]
    assert len(hit) <= 1
    return hit[0] if hit else None


TWO = ["LR.AG15T99", "HEXPCSTPPPCAP.HER.PU"]


def test_registered_and_curated():
    c = CONNECTORS["uis"]
    assert c.area == "cultural" and c.access == "api" and c.raw_suffix == ".json.gz"
    assert not getattr(c, "requires_key", False)
    assert curated.supports_series(c)
    assert 20 <= len(c.DEFAULT_SERIES) <= 40
    assert curated.validate_series(list(c.DEFAULT_SERIES)) == list(c.DEFAULT_SERIES)
    assert "UNESCO Institute for Statistics" in c.attribution


@respx.mock
def test_download_and_parse(tmp_path):
    _mock_version()
    for sid in TWO:
        _mock(sid)
    res = Uis().parse(_download(TWO, tmp_path))
    rows = list(res.rows)
    assert res.complete and res.warnings == []
    assert res.series == TWO
    assert len(rows) == 6 + 4
    r = _get(rows, "LR.AG15T99", "IND", "2024")
    assert r.indicator == "LR.AG15T99" and r.dims == {}
    assert r.value == pytest.approx(_value("LR.AG15T99.json", "IND", 2024))
    assert _get(rows, "HEXPCSTPPPCAP.HER.PU", "CAN", "2024").value == pytest.approx(212.26366)
    names = {m.code: m.name for m in res.indicators}
    assert names["LR.AG15T99"] == "Adult literacy rate, population 15+ years, both sexes (%)"
    assert res.vintage == f"UIS data version {VERSION}"


def _value(fx, geo, year):
    return next(r["value"] for r in _fx(fx)["records"]
                if r["geoUnit"] == geo and r["year"] == year)


@respx.mock
def test_requests_pin_the_version_national_only(tmp_path):
    _mock_version()
    route = _mock("LR.AG15T99")
    _download(["LR.AG15T99"], tmp_path)
    req = route.calls[0].request
    assert req.headers["User-Agent"] == "KPI-Monitor/1.0"
    assert list(req.url.params.items()) == [
        ("indicator", "LR.AG15T99"), ("geoUnitType", "NATIONAL"),
        ("indicatorMetadata", "true"), ("version", VERSION)]


@respx.mock
def test_unknown_id_is_a_series_failure(tmp_path):
    _mock_version()
    _mock("LR.AG15T99")
    _mock("NOPE.XYZ", _fx("unknown.json"))
    res = Uis().parse(_download(["LR.AG15T99", "NOPE.XYZ"], tmp_path))
    assert res.complete is False
    assert res.warnings[0] == "incomplete: 1 of 2 series failed: NOPE.XYZ (unknown id)"
    assert {r.dataset for r in res.rows} == {"LR.AG15T99"}


@respx.mock
def test_empty_records_is_a_failure_not_zero_rows(tmp_path):
    _mock_version()
    _mock("LR.AG15T99")
    _mock("CR.1", {"hints": [], "records": [], "indicatorMetadata": []})
    res = Uis().parse(_download(["LR.AG15T99", "CR.1"], tmp_path))
    assert res.complete is False and "CR.1 (no rows)" in res.warnings[0]


@respx.mock
def test_http_400_is_a_series_failure(tmp_path):
    # the API answers 400 when a query would exceed 100,000 records
    _mock_version()
    _mock("LR.AG15T99")
    _mock("BIG.ONE", {"detail": "too many records"}, status=400)
    res = Uis().parse(_download(["LR.AG15T99", "BIG.ONE"], tmp_path))
    assert res.complete is False and "BIG.ONE (HTTP 400)" in res.warnings[0]


@respx.mock
def test_all_series_failed_raises(tmp_path):
    _mock_version()
    _mock("NOPE.XYZ", _fx("unknown.json"))
    with pytest.raises(curated.AllSeriesFailed):
        Uis().parse(_download(["NOPE.XYZ"], tmp_path))


@respx.mock
def test_html_with_status_200_raises_clear_error(tmp_path):
    _mock_version()
    respx.get(DATA).mock(return_value=httpx.Response(
        200, text="<!doctype html><html><body>Maintenance</body></html>",
        headers={"content-type": "text/html"}))
    with pytest.raises(ValueError, match="UIS answered HTTP 200 with something that is not JSON"):
        _download(["LR.AG15T99"], tmp_path)


@respx.mock
def test_html_version_answer_raises_clear_error(tmp_path):
    respx.get(f"{API}/versions/default").mock(return_value=httpx.Response(
        200, text="<html></html>", headers={"content-type": "text/html"}))
    with pytest.raises(ValueError, match="UIS answered HTTP 200 with something that is not JSON"):
        _download(["LR.AG15T99"], tmp_path)


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr(Uis, "RETRY_PAUSE", 0)


@respx.mock
def test_server_error_fails_only_that_series(tmp_path):
    _mock_version()
    _mock("LR.AG15T99")
    route = _mock("CR.1", {}, status=504)
    res = Uis().parse(_download(["LR.AG15T99", "CR.1"], tmp_path))
    assert route.call_count == 2  # one retry
    assert res.complete is False
    assert res.warnings[0] == "incomplete: 1 of 2 series failed: CR.1 (HTTP 504)"


@respx.mock
def test_server_error_is_retried_once(tmp_path):
    _mock_version()
    respx.get(DATA, params={"indicator": "LR.AG15T99"}).mock(side_effect=[
        httpx.Response(502), httpx.Response(200, json=_fx("LR.AG15T99.json"))])
    res = Uis().parse(_download(["LR.AG15T99"], tmp_path))
    assert res.complete and len(list(res.rows)) == 6


@respx.mock
def test_timeout_fails_only_that_series(tmp_path):
    _mock_version()
    _mock("LR.AG15T99")
    respx.get(DATA, params={"indicator": "CR.1"}).mock(side_effect=httpx.ConnectTimeout("x"))
    res = Uis().parse(_download(["LR.AG15T99", "CR.1"], tmp_path))
    assert res.complete is False and "CR.1 (ConnectTimeout)" in res.warnings[0]


@respx.mock
def test_version_server_error_fails_the_run(tmp_path):
    respx.get(f"{API}/versions/default").mock(return_value=httpx.Response(503))
    with pytest.raises(RuntimeError, match="UIS HTTP 503"):
        _download(["LR.AG15T99"], tmp_path)


@respx.mock
def test_version_is_retried_once(tmp_path):
    respx.get(f"{API}/versions/default").mock(side_effect=[
        httpx.Response(503), httpx.Response(200, json=_fx("versions_default.json"))])
    _mock("LR.AG15T99")
    assert Uis().parse(_download(["LR.AG15T99"], tmp_path)).complete


@respx.mock
def test_version_timeout_twice_fails_the_run_without_url(tmp_path):
    respx.get(f"{API}/versions/default").mock(side_effect=httpx.ConnectTimeout("x"))
    with pytest.raises(RuntimeError, match=r"^UIS request failed \(ConnectTimeout\)$"):
        _download(["LR.AG15T99"], tmp_path)


@respx.mock
def test_three_retryable_failures_in_a_row_fail_the_run(tmp_path):
    _mock_version()
    for sid in ("A.1", "A.2", "A.3"):
        _mock(sid, {}, status=502)
    later = _mock("A.4", {}, status=502)
    with pytest.raises(RuntimeError, match="UIS unreachable"):
        _download(["A.1", "A.2", "A.3", "A.4"], tmp_path)
    assert not later.called


@respx.mock
def test_retryable_failures_count_only_in_a_row(tmp_path):
    _mock_version()
    for sid in ("A.1", "A.2", "A.3"):
        _mock(sid, {}, status=502)
    _mock("LR.AG15T99")
    res = Uis().parse(_download(["A.1", "A.2", "LR.AG15T99", "A.3"], tmp_path))
    assert "3 of 4 series failed" in res.warnings[0]


@respx.mock
def test_redirect_is_a_series_failure_and_not_followed(tmp_path):
    _mock_version()
    _mock("LR.AG15T99")
    respx.get(DATA, params={"indicator": "MOVED"}).mock(return_value=httpx.Response(
        302, headers={"location": "https://elsewhere.example/x"}))
    elsewhere = respx.get("https://elsewhere.example/x").mock(
        return_value=httpx.Response(200, json=_fx("LR.AG15T99.json")))
    dest = tmp_path / "raw.json.gz"
    with httpx.Client(follow_redirects=True) as client:  # as in the pipeline
        Uis().download(client, dest, series=["LR.AG15T99", "MOVED"])
    res = Uis().parse(dest)
    assert "MOVED (HTTP 302)" in res.warnings[0] and not elsewhere.called


@respx.mock
def test_records_without_country_are_skipped_with_a_warning(tmp_path):
    _mock_version()
    body = _fx("LR.AG15T99.json")
    body["records"][0] = {**body["records"][0], "geoUnit": ""}
    _mock("LR.AG15T99", body)
    res = Uis().parse(_download(["LR.AG15T99"], tmp_path))
    assert len(list(res.rows)) == 5 and res.complete
    assert res.warnings == ["LR.AG15T99: 1 rows without a country skipped"]


@respx.mock
def test_magnitudes(tmp_path):
    _mock_version()
    body = _fx("LR.AG15T99.json")
    recs = body["records"]
    recs[0] = {**recs[0], "value": None, "magnitude": "SUPP"}
    recs[1] = {**recs[1], "value": 0, "magnitude": "NA"}
    recs[2] = {**recs[2], "value": None, "magnitude": None}
    _mock("LR.AG15T99", body)
    rows = list(Uis().parse(_download(["LR.AG15T99"], tmp_path)).rows)
    by_key = {(r.country, r.period): r.value for r in rows}
    assert by_key[(recs[0]["geoUnit"], str(recs[0]["year"]))] == "SUPP"
    assert by_key[(recs[1]["geoUnit"], str(recs[1]["year"]))] == "NA"
    assert (recs[2]["geoUnit"], str(recs[2]["year"])) not in by_key
    assert len(rows) == 5


def test_parse_is_deterministic(tmp_path):
    with respx.mock:
        _mock_version()
        for sid in TWO:
            _mock(sid)
        raw = _download(TWO, tmp_path)
    a, b = Uis().parse(raw), Uis().parse(raw)
    assert list(a.rows) == list(b.rows)
    assert a.indicators == b.indicators and a.vintage == b.vintage


@pytest.mark.parametrize("content", [b"", b"<html>oops</html>", gzip.compress(b"<html></html>"),
                                     gzip.compress(b'{"format": "other"}')])
def test_parse_rejects_non_raw_files(tmp_path, content):
    p = tmp_path / "raw.json.gz"
    p.write_bytes(content)
    with pytest.raises(ValueError, match="UIS raw file"):
        Uis().parse(p)


@respx.mock
def test_incomplete_run_removes_nothing_end_to_end(db_session, session_factory):
    from sqlalchemy import func, select

    from app.core import pipeline
    from app.models import DataPoint, Source

    src = Source(slug="uis", name="UIS", area="cultural", access="api", config={"series": TWO})
    db_session.add(src)
    db_session.flush()
    _mock_version()
    _mock("LR.AG15T99")
    her = _mock("HEXPCSTPPPCAP.HER.PU")
    assert pipeline.run_source(session_factory, "uis").status == "baseline"
    her.mock(return_value=httpx.Response(503))
    run = pipeline.run_source(session_factory, "uis")
    assert run.status == "no_change" and run.removed == 0
    assert run.error.startswith("incomplete: 1 of 2 series failed: HEXPCSTPPPCAP.HER.PU")
    assert db_session.scalar(select(func.count()).select_from(DataPoint).where(
        DataPoint.source_id == src.id, DataPoint.dataset == "HEXPCSTPPPCAP.HER.PU")) == 4


# --- review wave I1: a release run with one series failing ----------------------------------

def _restated(sid: str, factor: float) -> dict:
    body = _fx(f"{sid}.json")
    for rec in body["records"]:
        if isinstance(rec.get("value"), (int, float)):
            rec["value"] = rec["value"] * factor
    return body


@respx.mock
def test_release_run_with_a_failed_series_then_recovery_is_silent(db_session, session_factory,
                                                                  monkeypatch):
    from app.core import pipeline
    from app.models import Change, Source
    from sqlalchemy import func, select

    monkeypatch.setattr(Uis, "RETRY_PAUSE", 0, raising=False)
    db_session.add(Source(slug="uis", name="UIS", area="cultural", access="api",
                          config={"series": TWO}))
    db_session.flush()
    version = respx.get(f"{API}/versions/default").mock(
        return_value=httpx.Response(200, json=_fx("versions_default.json")))
    lit = _mock(TWO[0])
    _mock(TWO[1])
    assert pipeline.run_source(session_factory, "uis").status == "baseline"
    # release v2: literacy restated, spending fails (404) and keeps its v1 values
    v2 = {**_fx("versions_default.json"), "version": "20270301-aaaaaaaa"}
    version.mock(return_value=httpx.Response(200, json=v2))
    lit.mock(return_value=httpx.Response(200, json=_restated(TWO[0], 1.01)))
    spend = _mock(TWO[1], body={"detail": "not found"}, status=404)
    run = pipeline.run_source(session_factory, "uis")
    assert run.status == "baseline" and "new release" in run.error, run.error
    # same release, spending back with its restated history: no alerts for it
    spend.mock(return_value=httpx.Response(200, json=_restated(TWO[1], 1.02)))
    run = pipeline.run_source(session_factory, "uis")
    assert run.status == "no_change" and run.altered == 0, run.error
    assert db_session.scalar(select(func.count()).select_from(Change)) == 0
