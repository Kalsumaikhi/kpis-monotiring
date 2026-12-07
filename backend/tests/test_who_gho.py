import gzip
import json
from pathlib import Path

import httpx
import pytest
import respx

from app.connectors import curated
from app.connectors.registry import CONNECTORS
from app.connectors.who_gho import WhoGho

FX = Path(__file__).parent / "fixtures" / "who_gho"
API = "https://ghoapi.azureedge.net/api"


def _fx(name: str) -> dict:
    return json.loads((FX / name).read_text())


def _mock_indicator_list():
    respx.get(f"{API}/Indicator").mock(return_value=httpx.Response(200, json=_fx("Indicator.json")))


def _mock(sid: str, name: str | None = None):
    return respx.get(f"{API}/{sid}").mock(
        return_value=httpx.Response(200, json=_fx(name or f"{sid}.json")))


def _mock_uhc_pages():
    # The live service answered every default in one response (no nextLink); the second page
    # here is the same real rows split in two, to cover server-side paging.
    page2 = respx.get(f"{API}/UHC_INDEX_REPORTED", params={"$skip": "3"}).mock(
        return_value=httpx.Response(200, json=_fx("UHC_INDEX_REPORTED_page2.json")))
    page1 = respx.get(f"{API}/UHC_INDEX_REPORTED").mock(
        return_value=httpx.Response(200, json=_fx("UHC_INDEX_REPORTED_page1.json")))
    return page1, page2


def _download(series, tmp_path) -> Path:
    dest = tmp_path / "raw.json.gz"
    with httpx.Client() as client:
        WhoGho().download(client, dest, series=series)
    return dest


def _get(rows, sid, country, period, **dims):
    hit = [r for r in rows if (r.dataset, r.country, r.period) == (sid, country, period)
           and dict(r.dims) == dims]
    assert len(hit) <= 1
    return hit[0] if hit else None


def test_registered_and_curated():
    c = CONNECTORS["who-gho"]
    assert c.area == "social" and c.access == "api" and c.raw_suffix == ".json.gz"
    assert not getattr(c, "requires_key", False)
    assert curated.supports_series(c)
    assert 25 <= len(c.DEFAULT_SERIES) <= 40
    assert curated.validate_series(list(c.DEFAULT_SERIES)) == list(c.DEFAULT_SERIES)
    assert {"WHOSIS_000001", "UHC_INDEX_REPORTED"} <= set(c.DEFAULT_SERIES)
    assert "WHO" in c.attribution


@respx.mock
def test_download_and_parse(tmp_path):
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    _mock("MDG_0000000007")
    raw = _download(["WHOSIS_000001", "MDG_0000000007"], tmp_path)
    res = WhoGho().parse(raw)
    rows = list(res.rows)
    assert res.complete and res.warnings == []
    assert res.series == ["WHOSIS_000001", "MDG_0000000007"]
    assert len(rows) == 10 + 6
    r = _get(rows, "WHOSIS_000001", "DEU", "2022", sex="FMLE")
    assert r.indicator == "WHOSIS_000001" and r.value == 82.8
    # aggregates are kept as WHO codes, with their spatial type as a dim
    assert _get(rows, "WHOSIS_000001", "GLOBAL", "2021", sex="BTSX", spatial_type="GLOBAL").value == 71.5
    assert _get(rows, "WHOSIS_000001", "WB_UMI", "2021", sex="BTSX",
                spatial_type="WORLDBANKINCOMEGROUP").value == 74.7
    r = _get(rows, "MDG_0000000007", "GIN", "2005", sex="BTSX", agegroup="YEARSUNDER5",
             wealthquintile="WQ3")
    assert r.value == pytest.approx(143.436515721)
    names = {m.code: m.name for m in res.indicators}
    assert names["WHOSIS_000001"] == "Life expectancy at birth (years)"
    assert names["MDG_0000000007"].startswith("Under-five mortality rate")
    assert res.vintage == "WHO GHO (latest update 2026-10-01)"


@respx.mock
def test_requests_select_and_count_and_user_agent(tmp_path):
    _mock_indicator_list()
    route = _mock("WHOSIS_000001")
    _download(["WHOSIS_000001"], tmp_path)
    req = route.calls[0].request
    assert req.headers["User-Agent"] == "KPI-Monitor/1.0"
    assert req.url.params["$count"] == "true"
    assert "NumericValue" in req.url.params["$select"]


@respx.mock
def test_odata_paging_follows_next_link(tmp_path):
    _mock_indicator_list()
    page1, page2 = _mock_uhc_pages()
    res = WhoGho().parse(_download(["UHC_INDEX_REPORTED"], tmp_path))
    rows = list(res.rows)
    assert page1.called and page2.called
    assert len(rows) == 6 and res.complete
    assert _get(rows, "UHC_INDEX_REPORTED", "IND", "2021").value == 67.0


@respx.mock
def test_paging_short_of_count_fails_the_run(tmp_path):
    _mock_indicator_list()
    body = _fx("UHC_INDEX_REPORTED_page1.json")
    del body["@odata.nextLink"]  # the server stops early: 3 rows of 6
    respx.get(f"{API}/UHC_INDEX_REPORTED").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(Exception, match="3 of 6"):
        _download(["UHC_INDEX_REPORTED"], tmp_path)


@respx.mock
def test_failed_later_page_fails_the_run(tmp_path):
    _mock_indicator_list()
    later = respx.get(f"{API}/UHC_INDEX_REPORTED", params={"$skip": "3"}).mock(
        return_value=httpx.Response(503))
    respx.get(f"{API}/UHC_INDEX_REPORTED").mock(
        return_value=httpx.Response(200, json=_fx("UHC_INDEX_REPORTED_page1.json")))
    with pytest.raises(RuntimeError, match="WHO GHO paging failed \\(HTTP 503\\)"):
        _download(["UHC_INDEX_REPORTED"], tmp_path)
    assert later.call_count == 1  # a later page is not retried


@respx.mock
def test_missing_odata_count_raises_clear_error(tmp_path):
    _mock_indicator_list()
    body = _fx("WHOSIS_000001.json")
    del body["@odata.count"]
    respx.get(f"{API}/WHOSIS_000001").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(ValueError, match="WHO GHO answer lacks @odata.count"):
        _download(["WHOSIS_000001"], tmp_path)


@respx.mock
def test_next_link_to_another_host_fails_the_run(tmp_path):
    _mock_indicator_list()
    body = _fx("UHC_INDEX_REPORTED_page1.json")
    body["@odata.nextLink"] = "https://evil.example/api/UHC_INDEX_REPORTED?$skip=3"
    respx.get(f"{API}/UHC_INDEX_REPORTED").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(ValueError, match="next page"):
        _download(["UHC_INDEX_REPORTED"], tmp_path)


@respx.mock
def test_unknown_id_is_a_series_failure(tmp_path):
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    respx.get(f"{API}/NOT_A_CODE").mock(return_value=httpx.Response(404))
    res = WhoGho().parse(_download(["WHOSIS_000001", "NOT_A_CODE"], tmp_path))
    assert res.complete is False
    assert res.warnings[0] == "incomplete: 1 of 2 series failed: NOT_A_CODE (unknown id)"
    assert {r.dataset for r in res.rows} == {"WHOSIS_000001"}


@respx.mock
def test_empty_series_is_a_failure_not_zero_rows(tmp_path):
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    respx.get(f"{API}/EMPTY_ONE").mock(return_value=httpx.Response(
        200, json={"@odata.context": "x", "@odata.count": 0, "value": []}))
    res = WhoGho().parse(_download(["WHOSIS_000001", "EMPTY_ONE"], tmp_path))
    assert res.complete is False
    assert "EMPTY_ONE (no rows)" in res.warnings[0]


@respx.mock
def test_all_series_failed_raises(tmp_path):
    _mock_indicator_list()
    respx.get(f"{API}/NOT_A_CODE").mock(return_value=httpx.Response(404))
    with pytest.raises(curated.AllSeriesFailed):
        WhoGho().parse(_download(["NOT_A_CODE"], tmp_path))


@respx.mock
def test_html_with_status_200_raises_clear_error(tmp_path):
    _mock_indicator_list()
    respx.get(f"{API}/WHOSIS_000001").mock(return_value=httpx.Response(
        200, text="<!DOCTYPE html><html><body>Service unavailable</body></html>",
        headers={"content-type": "text/html"}))
    with pytest.raises(ValueError, match="WHO GHO answered HTTP 200 with something that is not"):
        _download(["WHOSIS_000001"], tmp_path)


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr(WhoGho, "RETRY_PAUSE", 0)


@respx.mock
def test_gateway_timeout_fails_only_that_series(tmp_path):
    # live 2026-12-02: the CDN answered 504 for one indicator mid-run; the rest were fine
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    route = respx.get(f"{API}/MDG_0000000007").mock(return_value=httpx.Response(504))
    res = WhoGho().parse(_download(["WHOSIS_000001", "MDG_0000000007"], tmp_path))
    assert route.call_count == 2  # one retry
    assert res.complete is False
    assert res.warnings[0] == "incomplete: 1 of 2 series failed: MDG_0000000007 (HTTP 504)"
    assert {r.dataset for r in res.rows} == {"WHOSIS_000001"}


@respx.mock
def test_server_error_is_retried_once(tmp_path):
    _mock_indicator_list()
    respx.get(f"{API}/WHOSIS_000001").mock(side_effect=[
        httpx.Response(504), httpx.Response(200, json=_fx("WHOSIS_000001.json"))])
    res = WhoGho().parse(_download(["WHOSIS_000001"], tmp_path))
    assert res.complete and len(list(res.rows)) == 10


@respx.mock
def test_timeout_fails_only_that_series_without_url(tmp_path):
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    respx.get(f"{API}/MDG_0000000007").mock(side_effect=httpx.ReadTimeout("timed out"))
    res = WhoGho().parse(_download(["WHOSIS_000001", "MDG_0000000007"], tmp_path))
    assert res.complete is False
    assert "MDG_0000000007 (ReadTimeout)" in res.warnings[0]
    assert "http" not in res.warnings[0].lower()


@respx.mock
def test_server_error_on_every_series_fails_the_run(tmp_path):
    _mock_indicator_list()
    respx.get(f"{API}/WHOSIS_000001").mock(return_value=httpx.Response(500))
    raw = _download(["WHOSIS_000001"], tmp_path)
    with pytest.raises(curated.AllSeriesFailed):
        WhoGho().parse(raw)


@respx.mock
def test_indicator_list_failure_keeps_existing_names(tmp_path):
    # no metadata at all: the pipeline then leaves stored names alone (never codes over names)
    respx.get(f"{API}/Indicator").mock(return_value=httpx.Response(500))
    _mock("WHOSIS_000001")
    res = WhoGho().parse(_download(["WHOSIS_000001"], tmp_path))
    assert res.complete and len(list(res.rows)) == 10
    assert res.indicators == []


@respx.mock
def test_code_missing_from_a_good_indicator_list_is_named_by_its_code(tmp_path):
    respx.get(f"{API}/Indicator").mock(return_value=httpx.Response(
        200, json={"@odata.context": "x", "value": []}))
    _mock("WHOSIS_000001")
    res = WhoGho().parse(_download(["WHOSIS_000001"], tmp_path))
    assert [(m.code, m.name) for m in res.indicators] == [("WHOSIS_000001", "WHOSIS_000001")]


@respx.mock
def test_three_retryable_failures_in_a_row_fail_the_run(tmp_path):
    _mock_indicator_list()
    for sid in ("A1", "A2", "A3"):
        respx.get(f"{API}/{sid}").mock(return_value=httpx.Response(504))
    later = respx.get(f"{API}/A4").mock(return_value=httpx.Response(504))
    with pytest.raises(RuntimeError, match="WHO GHO unreachable"):
        _download(["A1", "A2", "A3", "A4"], tmp_path)
    assert not later.called


@respx.mock
def test_retryable_failures_count_only_in_a_row(tmp_path):
    _mock_indicator_list()
    for sid in ("A1", "A2", "A4", "A5"):
        respx.get(f"{API}/{sid}").mock(return_value=httpx.Response(503))
    _mock("WHOSIS_000001")
    respx.get(f"{API}/NOT_A_CODE").mock(return_value=httpx.Response(404))
    res = WhoGho().parse(_download(["A1", "A2", "WHOSIS_000001", "A4", "NOT_A_CODE", "A5"],
                                   tmp_path))
    assert "5 of 6 series failed" in res.warnings[0]


@respx.mock
def test_more_rows_than_count_fails_early(tmp_path):
    _mock_indicator_list()
    body = _fx("UHC_INDEX_REPORTED_page1.json")
    body["@odata.count"] = 2
    page2 = respx.get(f"{API}/UHC_INDEX_REPORTED", params={"$skip": "3"}).mock(
        return_value=httpx.Response(200, json=_fx("UHC_INDEX_REPORTED_page2.json")))
    respx.get(f"{API}/UHC_INDEX_REPORTED").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(ValueError, match="more rows than"):
        _download(["UHC_INDEX_REPORTED"], tmp_path)
    assert not page2.called


@respx.mock
def test_repeating_next_link_fails(tmp_path):
    _mock_indicator_list()
    body = _fx("UHC_INDEX_REPORTED_page2.json")
    body["@odata.count"] = 600
    body["@odata.nextLink"] = _fx("UHC_INDEX_REPORTED_page1.json")["@odata.nextLink"]
    respx.get(f"{API}/UHC_INDEX_REPORTED", params={"$skip": "3"}).mock(
        return_value=httpx.Response(200, json=body))
    first = _fx("UHC_INDEX_REPORTED_page1.json")
    first["@odata.count"] = 600
    respx.get(f"{API}/UHC_INDEX_REPORTED").mock(return_value=httpx.Response(200, json=first))
    with pytest.raises(ValueError, match="repeats"):
        _download(["UHC_INDEX_REPORTED"], tmp_path)


@respx.mock
def test_redirect_is_a_series_failure_and_not_followed(tmp_path):
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    respx.get(f"{API}/MOVED").mock(return_value=httpx.Response(
        301, headers={"location": "https://elsewhere.example/api/MOVED"}))
    elsewhere = respx.get("https://elsewhere.example/api/MOVED").mock(
        return_value=httpx.Response(200, json=_fx("WHOSIS_000001.json")))
    dest = tmp_path / "raw.json.gz"
    with httpx.Client(follow_redirects=True) as client:  # as in the pipeline
        WhoGho().download(client, dest, series=["WHOSIS_000001", "MOVED"])
    res = WhoGho().parse(dest)
    assert "MOVED (HTTP 301)" in res.warnings[0]
    assert not elsewhere.called


@respx.mock
def test_empty_string_dims_are_absent_and_rows_without_country_skipped(tmp_path):
    _mock_indicator_list()
    body = _fx("UHC_INDEX_REPORTED_page2.json")
    body.pop("@odata.nextLink", None)
    body["@odata.count"] = 3
    body["value"][0].update({"Dim1Type": "SEX", "Dim1": ""})
    body["value"][1].update({"Dim2Type": "", "Dim2": "X"})
    body["value"][2].update({"SpatialDim": ""})
    respx.get(f"{API}/UHC_INDEX_REPORTED").mock(return_value=httpx.Response(200, json=body))
    res = WhoGho().parse(_download(["UHC_INDEX_REPORTED"], tmp_path))
    rows = list(res.rows)
    assert len(rows) == 2 and all(r.dims == {} for r in rows)
    assert res.complete
    assert res.warnings == ["UHC_INDEX_REPORTED: 1 rows without a country skipped"]


def test_parse_streams_rows(tmp_path):
    with respx.mock:
        _mock_indicator_list()
        _mock("WHOSIS_000001")
        raw = _download(["WHOSIS_000001"], tmp_path)
    res = WhoGho().parse(raw)
    assert not isinstance(res.rows, (list, tuple))
    assert len(list(res.rows)) == 10


@respx.mock
def test_series_id_is_quoted_in_the_path(tmp_path):
    _mock_indicator_list()
    route = respx.get(url__regex=r"^https://ghoapi\.azureedge\.net/api/A%2FB%3Fx.*").mock(
        return_value=httpx.Response(404))
    _mock("WHOSIS_000001")
    _download(["WHOSIS_000001", "A/B?x"], tmp_path)
    assert route.called


def test_parse_is_deterministic(tmp_path):
    with respx.mock:
        _mock_indicator_list()
        _mock("WHOSIS_000001")
        _mock("MDG_0000000007")
        raw = _download(["MDG_0000000007", "WHOSIS_000001"], tmp_path)
    a, b = WhoGho().parse(raw), WhoGho().parse(raw)
    assert list(a.rows) == list(b.rows)
    assert a.indicators == b.indicators and a.vintage == b.vintage


@pytest.mark.parametrize("content", [b"", b"<html>oops</html>", gzip.compress(b"<html></html>"),
                                     gzip.compress(b'{"format": "other"}\n')])
def test_parse_rejects_non_raw_files(tmp_path, content):
    p = tmp_path / "raw.json.gz"
    p.write_bytes(content)
    with pytest.raises(ValueError, match="WHO GHO raw file"):
        WhoGho().parse(p)


def test_parse_rejects_truncated_raw(tmp_path):
    with respx.mock:
        _mock_indicator_list()
        _mock("WHOSIS_000001")
        raw = _download(["WHOSIS_000001"], tmp_path)
    lines = gzip.decompress(raw.read_bytes()).splitlines()
    cut = tmp_path / "cut.json.gz"
    cut.write_bytes(gzip.compress(b"\n".join(lines[:-1]) + b"\n"))  # no end line
    with pytest.raises(ValueError, match="truncated"):
        WhoGho().parse(cut)


@respx.mock
def test_incomplete_run_removes_nothing_end_to_end(db_session, session_factory):
    from sqlalchemy import func, select

    from app.core import pipeline
    from app.models import DataPoint, Source

    src = Source(slug="who-gho", name="WHO", area="social", access="api",
                 config={"series": ["WHOSIS_000001", "MDG_0000000007"]})
    db_session.add(src)
    db_session.flush()
    _mock_indicator_list()
    _mock("WHOSIS_000001")
    mdg = _mock("MDG_0000000007")
    first = pipeline.run_source(session_factory, "who-gho")
    assert first.status == "baseline" and first.rows_total == 16

    def count(sid):
        return db_session.scalar(select(func.count()).select_from(DataPoint).where(
            DataPoint.source_id == src.id, DataPoint.dataset == sid))

    assert count("MDG_0000000007") == 6
    mdg.mock(return_value=httpx.Response(504))
    second = pipeline.run_source(session_factory, "who-gho")
    assert second.status == "no_change" and second.removed == 0
    assert second.error.startswith("incomplete: 1 of 2 series failed: MDG_0000000007 (HTTP 504)")
    assert count("MDG_0000000007") == 6 and count("WHOSIS_000001") == 10
