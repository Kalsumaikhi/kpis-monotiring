import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from app.connectors import curated
from app.connectors.oecd import BASE, Oecd, split_id
from app.connectors.registry import CONNECTORS

FX = Path(__file__).parent / "fixtures" / "oecd"
CLI = "OECD.SDD.STES,DSD_STES@DF_CLI/.M.LI+BCICP+CCICP......"
QNA = "OECD.SDD.NAD,DSD_NAMAIN1@DF_QNA_EXPENDITURE_GROWTH_OECD/Q.....B1GQ......."
CLI_URL = f"{BASE}/data/OECD.SDD.STES%2CDSD_STES%40DF_CLI/.M.LI+BCICP+CCICP......"
QNA_URL = (f"{BASE}/data/OECD.SDD.NAD%2CDSD_NAMAIN1%40DF_QNA_EXPENDITURE_GROWTH_OECD/"
           "Q.....B1GQ.......")


def _conn() -> Oecd:
    c = Oecd()
    c.delay = 0
    return c


def _csv(name: str) -> bytes:
    return (FX / name).read_bytes()


def _run(tmp_path: Path, series: list[str]):
    raw = tmp_path / "raw.zip"
    with httpx.Client() as client:
        _conn().download(client, raw, series=series)
    return raw, _conn().parse(raw)


def test_registered_and_defaults():
    c = CONNECTORS["oecd"]
    assert (c.raw_suffix, c.area, c.access) == (".zip", "economic", "api")
    assert "OECD" in c.attribution
    assert curated.supports_series(c)
    assert 15 <= len(c.DEFAULT_SERIES) <= 25
    assert curated.validate_series(list(c.DEFAULT_SERIES)) == list(c.DEFAULT_SERIES)
    for s in c.DEFAULT_SERIES:
        split_id(s)  # every default is a well-formed id


@pytest.mark.parametrize("sid,ok", [
    ("OECD.SDD.STES,DSD_STES@DF_CLI", ("OECD.SDD.STES,DSD_STES@DF_CLI", "all")),
    ("OECD.SDD.STES,DSD_STES@DF_CLI,4.1/USA.M", ("OECD.SDD.STES,DSD_STES@DF_CLI,4.1", "USA.M")),
    ("OECD.SDD.STES,DSD_STES@DF_CLI/", ("OECD.SDD.STES,DSD_STES@DF_CLI", "all")),
])
def test_split_id(sid, ok):
    assert split_id(sid) == ok


@pytest.mark.parametrize("sid", ["DF_CLI", "OECD,DF CLI", "A,B/../x?y", "A,B/k#", "../x,y"])
def test_split_id_rejects(sid):
    with pytest.raises(ValueError):
        split_id(sid)


@respx.mock
def test_download_and_parse(tmp_path):
    cli = respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    respx.get(QNA_URL).mock(return_value=httpx.Response(200, content=_csv("qna.csv")))
    raw, res = _run(tmp_path, [CLI, QNA])
    req = cli.calls.last.request
    assert req.url.params["format"] == "csvfile"
    assert req.headers["User-Agent"] == "KPI-Monitor/1.0"
    rows = list(res.rows)
    assert res.complete is True and res.warnings == []
    assert len(rows) == 15
    assert {r.dataset for r in rows} == {CLI, QNA}
    assert {i.code for i in res.indicators} == {f"{CLI}|LI", f"{CLI}|BCICP", f"{QNA}|B1GQ"}
    usa = [r for r in rows if r.country == "USA" and r.period == "2025-10"]
    assert len(usa) == 1 and usa[0].value == "99.68441" and usa[0].indicator == f"{CLI}|LI"
    jpn = [r for r in rows if r.country == "JPN" and r.period == "2025-Q2"]
    assert {dict(r.dims)["TRANSFORMATION"]: r.value for r in jpn} == {
        "GCM": "4.852014287", "GY": "1.887704145"}
    # the raw file alone drives the parse (re-parse gives the same rows)
    assert list(_conn().parse(raw).rows) == rows
    with zipfile.ZipFile(raw) as z:
        assert json.loads(z.read("manifest.json"))["series"] == [CLI, QNA]


@respx.mock
def test_unknown_dataflow_is_a_series_failure(tmp_path):
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    bad = "OECD.SDD.STES,DSD_STES@DF_NOPE"
    respx.get(f"{BASE}/data/OECD.SDD.STES%2CDSD_STES%40DF_NOPE/all").mock(
        return_value=httpx.Response(
            404, text="Could not find Dataflow and/or DSD related with this data request"))
    _raw, res = _run(tmp_path, [CLI, bad])
    assert res.complete is False
    assert res.warnings[0].startswith("incomplete: 1 of 2 series failed")
    assert f"{bad} (unknown id)" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {CLI}


@respx.mock
def test_html_with_status_200_is_a_series_failure(tmp_path):
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    respx.get(QNA_URL).mock(return_value=httpx.Response(
        200, text="<!DOCTYPE html><html><body>Just a moment...</body></html>",
        headers={"content-type": "text/html"}))
    _raw, res = _run(tmp_path, [CLI, QNA])
    assert res.complete is False
    assert "not SDMX-CSV" in res.warnings[0]
    assert {r.dataset for r in res.rows} == {CLI}


@respx.mock
def test_no_results_rate_limit_and_transport_errors(tmp_path):
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    respx.get(QNA_URL).mock(return_value=httpx.Response(404, text="NoResultsFound"))
    respx.get(f"{BASE}/data/A%2CB/all").mock(return_value=httpx.Response(429))
    respx.get(f"{BASE}/data/A%2CC/all").mock(side_effect=httpx.ConnectError("boom"))
    _raw, res = _run(tmp_path, [CLI, QNA, "A,C", "A,B"])
    w = res.warnings[0]
    assert w.startswith("incomplete: 3 of 4 series failed")
    assert f"{QNA} (no data for this key)" in w
    assert "A,B (HTTP 429)" in w and "A,C (ConnectError)" in w
    assert "boom" not in w


@respx.mock
def test_bad_id_is_not_requested(tmp_path):
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    _raw, res = _run(tmp_path, [CLI, "bad id"])
    assert len(respx.calls) == 1
    assert "bad id (malformed id)" in res.warnings[0]


@respx.mock
def test_all_series_failed_fails_the_run(tmp_path):
    respx.get(CLI_URL).mock(return_value=httpx.Response(500))
    raw = tmp_path / "raw.zip"
    with httpx.Client() as client:
        _conn().download(client, raw, series=[CLI])
    with pytest.raises(curated.AllSeriesFailed):
        _conn().parse(raw)


@respx.mock
def test_header_only_and_malformed_files_fail_their_series(tmp_path):
    header = _csv("qna.csv").splitlines(keepends=True)[0]
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    respx.get(QNA_URL).mock(return_value=httpx.Response(200, content=header))
    respx.get(f"{BASE}/data/A%2CB/all").mock(return_value=httpx.Response(
        200, content=_csv("cli.csv") + b"OECD.SDD.STES:DSD_STES@DF_CLI(4.1),USA,M\r\n"))
    _raw, res = _run(tmp_path, [CLI, QNA, "A,B"])
    w = res.warnings[0]
    assert f"{QNA} (no observations)" in w
    assert "A,B (SDMX-CSV line 9" in w
    assert {r.dataset for r in res.rows} == {CLI}


def test_parse_rejects_raw_without_manifest(tmp_path):
    raw = tmp_path / "raw.zip"
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("x.csv", "a")
    with pytest.raises(ValueError, match="manifest"):
        _conn().parse(raw)


# --- review round 1 ---------------------------------------------------------------------------

@pytest.mark.parametrize("sid", ["A,B/.", "A,B/.."])
def test_dot_keys_are_rejected(sid):
    with pytest.raises(ValueError):
        split_id(sid)


def test_weekly_default_schedule():
    _m, _h, dom, month, dow = Oecd.default_cron.split()
    assert (dom, month) == ("*", "*") and dow != "*"


@respx.mock
def test_rate_limit_stops_the_remaining_series(tmp_path):
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    respx.get(QNA_URL).mock(return_value=httpx.Response(429))
    later = respx.get(url__startswith=f"{BASE}/data/A%2C").mock(
        return_value=httpx.Response(200, content=_csv("naag.csv")))
    _raw, res = _run(tmp_path, [CLI, QNA, "A,B", "A,C"])
    assert not later.called
    w = res.warnings[0]
    assert w.startswith("incomplete: 3 of 4 series failed")
    assert f"{QNA} (HTTP 429)" in w
    assert "A,B (rate limited (skipped))" in w and "A,C (rate limited (skipped))" in w


@respx.mock
def test_name_without_an_indicator_dimension(tmp_path):
    body = (b"DATAFLOW,REF_AREA,FREQ,TIME_PERIOD,OBS_VALUE\r\n"
            b"X:DSD@DF_X(1.0),FRA,A,2024,1.5\r\n")
    respx.get(f"{BASE}/data/OECD.X%2CDSD%40DF_X/all").mock(
        return_value=httpx.Response(200, content=body))
    _raw, res = _run(tmp_path, ["OECD.X,DSD@DF_X"])
    assert [(m.code, m.name) for m in res.indicators] == [("OECD.X,DSD@DF_X", "DF_X")]


@respx.mock
def test_csv_error_is_a_series_failure(tmp_path):
    header = _csv("cli.csv").splitlines(keepends=True)[0]
    respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    respx.get(QNA_URL).mock(return_value=httpx.Response(
        200, content=header + b'"' + b"x" * 200_000 + b'"\r\n'))
    _raw, res = _run(tmp_path, [CLI, QNA])
    assert res.complete is False and res.warnings[0].startswith("incomplete: 1 of 2")
    assert {r.dataset for r in res.rows} == {CLI}


@pytest.fixture
def piped(db_session, session_factory, monkeypatch):
    from app.connectors import registry
    from app.models import Source

    src = Source(slug="oecd", name="OECD", area="economic", access="api",
                 config={"series": [CLI, QNA]})
    db_session.add(src)
    db_session.flush()
    monkeypatch.setitem(registry.CONNECTORS, "oecd", _conn())
    return src, session_factory


@respx.mock
def test_pipeline_failed_series_kept_other_removals_held(piped, db_session):
    """Removals are scoped per failed series (review M4): the failed series' rows are left
    alone; the other series' big shrink is held for review by the removal guard."""
    from sqlalchemy import func, select

    from app.core import pipeline
    from app.models import DataPoint

    src, sf = piped
    cli = respx.get(CLI_URL).mock(return_value=httpx.Response(200, content=_csv("cli.csv")))
    qna = respx.get(QNA_URL).mock(return_value=httpx.Response(200, content=_csv("qna.csv")))
    run = pipeline.run_source(sf, "oecd")
    assert run.status == "baseline", run.error
    count = select(func.count()).select_from(DataPoint).where(DataPoint.source_id == src.id)
    assert db_session.scalar(count) == 15
    # next check: CLI comes back with fewer rows, QNA fails -> incomplete, nothing removed
    cli.mock(return_value=httpx.Response(200, content=b"".join(
        _csv("cli.csv").splitlines(keepends=True)[:3])))
    qna.mock(return_value=httpx.Response(500))
    run = pipeline.run_source(sf, "oecd")
    assert run.status != "failed", run.error
    assert "incomplete: 1 of 2 series failed" in (run.error or "")
    assert run.status == "suspect_pending" and run.removed > 0
    from app.models import PendingChange
    held = set(db_session.scalars(select(PendingChange.dataset).where(
        PendingChange.run_id == run.id, PendingChange.change_type == "removed")))
    assert held and QNA not in held
    assert db_session.scalar(count) == 15
