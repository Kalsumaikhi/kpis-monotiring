import base64
import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from app.connectors.registry import CONNECTORS
from app.connectors.sipri_at import SipriArmsTransfers

FX = Path(__file__).parent / "fixtures" / "sipri_at" / "arms_sample.zip"
API = "https://atbackend.sipri.org/api/p"


def _members(src: Path = FX) -> dict[str, str]:
    with zipfile.ZipFile(src) as z:
        return {n: z.read(n).decode("utf-8") for n in z.namelist()}


def _write(tmp_path: Path, members: dict[str, str]) -> Path:
    p = tmp_path / "raw.zip"
    with zipfile.ZipFile(p, "w") as z:
        for n, s in members.items():
            z.writestr(n, s)
    return p


def _get(rows, indicator, country, period):
    hit = [r for r in rows if (r.indicator, r.country, r.period) == (indicator, country, period)]
    assert len(hit) <= 1
    return hit[0].value if hit else None


def test_registered():
    c = CONNECTORS["sipri-at"]
    assert c.raw_suffix == ".zip"
    assert c.area == "military"
    assert c.attribution.startswith("Information from the Stockholm International Peace "
                                    "Research Institute (SIPRI) Arms Transfers Database")


def test_parse_rows():
    res = SipriArmsTransfers().parse(FX)
    rows = list(res.rows)
    assert res.complete is True
    assert {i.code for i in res.indicators} == {"tiv_imports", "tiv_exports"}
    assert {r.dataset for r in rows} == {"SIPRI-AT"}
    assert _get(rows, "tiv_imports", "Ukraine", "2023") == 4294
    assert _get(rows, "tiv_imports", "Afghanistan", "1955") == 4
    assert _get(rows, "tiv_exports", "United States", "2025") == 13980
    assert _get(rows, "tiv_imports", "World", "1950") == 8150
    assert _get(rows, "tiv_exports", "World", "1950") == 8150
    # "0 " means 0-0.5 m TIV: stored as 0; an empty cell (no deliveries) gives no row
    assert _get(rows, "tiv_imports", "Comoros", "2025") == 0
    assert _get(rows, "tiv_imports", "Comoros", "2024") is None
    # non-state actors keep the name as written
    assert _get(rows, "tiv_imports", "ANC (South Africa)*", "1988") == 0
    # range sums and percentage columns are not imported
    assert {r.period for r in rows} <= {str(y) for y in range(1950, 2026)}
    assert res.vintage == "SIPRI Arms Transfers Database (data to 2025)"


def test_parse_is_deterministic():
    a = SipriArmsTransfers().parse(FX)
    b = SipriArmsTransfers().parse(FX)
    assert list(a.rows) == list(b.rows)
    assert a.vintage == b.vintage


def test_empty_file_raises(tmp_path):
    p = tmp_path / "raw.zip"
    p.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        SipriArmsTransfers().parse(p)


def test_renamed_header_raises(tmp_path):
    m = _members()
    m["imports.csv"] = m["imports.csv"].replace("\nRecipient,", "\nImporter,")
    with pytest.raises(ValueError, match="header"):
        SipriArmsTransfers().parse(_write(tmp_path, m))


def test_html_instead_of_csv_raises(tmp_path):
    m = _members()
    m["exports.csv"] = "<!DOCTYPE html><html><body>Service unavailable</body></html>"
    with pytest.raises(ValueError, match="header"):
        SipriArmsTransfers().parse(_write(tmp_path, m))


def test_missing_member_raises(tmp_path):
    m = _members()
    del m["exports.csv"]
    with pytest.raises(ValueError, match="exports.csv"):
        SipriArmsTransfers().parse(_write(tmp_path, m))


def test_truncated_csv_raises(tmp_path):
    m = _members()
    m["imports.csv"] = "\n".join(l for l in m["imports.csv"].split("\n") if not l.startswith("Total"))
    with pytest.raises(ValueError, match="total"):
        SipriArmsTransfers().parse(_write(tmp_path, m))


def test_header_only_raises(tmp_path):
    m = _members()
    head, sep, _ = m["exports.csv"].partition("\nExports by,")
    m["exports.csv"] = head + sep + m["exports.csv"].split("\nExports by,")[1].split("\n")[0] + "\n"
    with pytest.raises(ValueError, match="total"):
        SipriArmsTransfers().parse(_write(tmp_path, m))


def _api_payload(text: str) -> dict:
    return {"bytes": base64.b64encode(text.encode("utf-8")).decode("ascii")}


@respx.mock
def test_download_writes_zip(tmp_path):
    m = _members()
    respx.get(f"{API}/trades/getMaxYear").mock(return_value=httpx.Response(200, text="2025"))
    route = respx.post(f"{API}/trades/import-export-csv/").mock(side_effect=[
        httpx.Response(200, json=_api_payload(m["imports.csv"])),
        httpx.Response(200, json=_api_payload(m["exports.csv"])),
    ])
    dest = tmp_path / "raw.zip"
    with httpx.Client() as client:
        SipriArmsTransfers().download(client, dest)
    assert _members(dest) == m
    bodies = [json.loads(c.request.content) for c in route.calls]
    years = [f for f in bodies[0]["filters"] if f["field"] == "Year range 1"][0]
    assert (years["value1"], years["value2"]) == ("1950", "2025")
    assert not any(f["field"] == "orderbyseller" for f in bodies[0]["filters"])
    assert any(f["field"] == "orderbyseller" for f in bodies[1]["filters"])
    assert not list(tmp_path.glob("*.part"))


@respx.mock
def test_download_html_response_raises(tmp_path):
    respx.get(f"{API}/trades/getMaxYear").mock(return_value=httpx.Response(200, text="2025"))
    respx.post(f"{API}/trades/import-export-csv/").mock(
        return_value=httpx.Response(200, text="<html>maintenance</html>", headers={"content-type": "text/html"}))
    dest = tmp_path / "raw.zip"
    with httpx.Client() as client, pytest.raises(RuntimeError, match="not the expected JSON"):
        SipriArmsTransfers().download(client, dest)
    assert not dest.exists()


@respx.mock
def test_download_bad_max_year_raises(tmp_path):
    respx.get(f"{API}/trades/getMaxYear").mock(return_value=httpx.Response(200, text="<html>"))
    with httpx.Client() as client, pytest.raises(RuntimeError, match="max year"):
        SipriArmsTransfers().download(client, tmp_path / "raw.zip")


@respx.mock
def test_download_http_error_raises(tmp_path):
    respx.get(f"{API}/trades/getMaxYear").mock(return_value=httpx.Response(503))
    with httpx.Client() as client, pytest.raises(httpx.HTTPStatusError):
        SipriArmsTransfers().download(client, tmp_path / "raw.zip")


def test_indicator_descriptions_explain_zero_tiv():
    from app.connectors.sipri_at import INDICATORS

    assert all("0 means less than 0.5" in i.description for i in INDICATORS)


@respx.mock
def test_transport_error_reports_only_its_type(tmp_path):
    import httpx
    from app.connectors.sipri_at import SipriArmsTransfers

    respx.get(f"{API}/trades/getMaxYear").mock(
        side_effect=httpx.ConnectError("connect to https://atbackend.sipri.org/x failed"))
    with pytest.raises(RuntimeError) as e:
        with httpx.Client() as client:
            SipriArmsTransfers().download(client, tmp_path / "raw.zip")
    assert str(e.value) == "SIPRI arms transfers request failed (ConnectError)"
