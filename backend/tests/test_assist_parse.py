"""Bulk KPI + source parsing for the Claude assistant (plan Task 4). No DB, no network."""

from __future__ import annotations

import io

import openpyxl
import pytest

from app.assist.parse import MAX_ROWS, parse_file, parse_paste


def kpis(res):
    return [(r["kpi_name"], r["source_name"], r["notes"]) for r in res["rows"]]


def test_parse_last_comma():
    res = parse_paste("GDP, current prices, IMF\nInflation rate,IMF")
    assert kpis(res) == [("GDP, current prices", "IMF", None), ("Inflation rate", "IMF", None)]
    assert res["invalid"] == [] and res["merged_duplicates"] == 0


def test_parse_tab_and_quotes():
    text = ('Military expenditure, % of GDP\tSIPRI\tworld, yearly\n'
            '"GDP, current prices",IMF\n'
            '"Life expectancy, total","WHO GHO","Sweden, yearly"\n'
            '\n   \n'
            'Unemployment rate\tOECD\n')
    assert kpis(parse_paste(text)) == [
        ("Military expenditure, % of GDP", "SIPRI", "world, yearly"),
        ("GDP, current prices", "IMF", None),
        ("Life expectancy, total", "WHO GHO", "Sweden, yearly"),
        ("Unemployment rate", "OECD", None),
    ]


def test_parse_invalid_lines_reported_with_line_numbers():
    res = parse_paste("just a KPI\n, IMF\nGDP,\n\nok, IMF\n\tFRED\na\tb\tc\td")
    assert kpis(res) == [("ok", "IMF", None)]
    lines = {i["line"]: i["reason"] for i in res["invalid"]}
    assert set(lines) == {1, 2, 3, 6, 7}  # blank line 4 is ignored, not invalid
    assert "source" in lines[1].lower()
    assert "kpi" in lines[2].lower()
    assert "source" in lines[3].lower()
    assert "kpi" in lines[6].lower()
    assert "too many" in lines[7].lower()


def test_parse_too_long_field_invalid():
    res = parse_paste(f"{'x' * 201}, IMF")
    assert res["rows"] == [] and res["invalid"][0]["line"] == 1


def test_parse_merges_duplicates():
    res = parse_paste("GDP, IMF\ngdp , imf\nGDP,  IMF\nGDP, World Bank\nGDP\tIMF\tSweden")
    assert kpis(res) == [("GDP", "IMF", None), ("GDP", "World Bank", None),
                         ("GDP", "IMF", "Sweden")]
    assert res["merged_duplicates"] == 2


def test_parse_skips_header_line():
    res = parse_paste("KPI name, Source name\nGDP, IMF")
    assert kpis(res) == [("GDP", "IMF", None)]


def test_parse_over_200_refused():
    ok = "\n".join(f"KPI {n}, IMF" for n in range(MAX_ROWS))
    assert len(parse_paste(ok)["rows"]) == MAX_ROWS
    with pytest.raises(ValueError, match="split into batches of 200"):
        parse_paste(ok + "\nOne more, IMF")
    # duplicates are merged before counting: 200 unique rows plus a repeat is fine
    assert len(parse_paste(ok + "\nKPI 0, imf")["rows"]) == MAX_ROWS


def _xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_xlsx_columns():
    data = _xlsx([["  Notes", "sourcename", "KPI  Name"],
                  ["US, monthly", "FRED", "Consumer prices"],
                  [None, None, None],
                  ["", "IMF", "GDP, current prices"],
                  ["x", "", "No source"],
                  [None, "fred", "consumer prices"]])
    res = parse_file("kpis.xlsx", data)
    assert kpis(res) == [("Consumer prices", "FRED", "US, monthly"),
                         ("GDP, current prices", "IMF", None),
                         ("consumer prices", "fred", None)]
    assert res["invalid"] == [{"line": 5, "reason": "missing source name"}]
    assert res["merged_duplicates"] == 0  # the notes differ, so row 6 is its own KPI
    res2 = parse_file("k.xlsx", _xlsx([["KPI name", "Source name"], ["A", "B"], ["a", "b"]]))
    assert kpis(res2) == [("A", "B", None)] and res2["merged_duplicates"] == 1


def test_parse_csv_file():
    data = "KPI name;Source name\nGDP, current prices;IMF\n".encode("utf-8-sig")
    assert kpis(parse_file("k.csv", data)) == [("GDP, current prices", "IMF", None)]


@pytest.mark.parametrize("name,data,msg", [
    ("k.txt", b"x", "xlsx or .csv"),
    ("k.csv", b"KPI name,Other\nA,B\n", "missing column: Source name"),
    ("k.xlsx", b"not a zip", "unreadable"),
])
def test_parse_file_errors(name, data, msg):
    with pytest.raises(ValueError, match=msg):
        parse_file(name, data)


def test_parse_file_over_200_refused():
    rows = [["KPI name", "Source name"]] + [[f"K{n}", "IMF"] for n in range(MAX_ROWS + 1)]
    with pytest.raises(ValueError, match="split into batches of 200"):
        parse_file("k.xlsx", _xlsx(rows))


def test_parse_line_numbers_follow_newlines_only():
    # a form feed is not a line break for the owner; \r\n is one break
    res = parse_paste("A, B\x0cC, D\r\nbad\r\n")
    assert kpis(res) == [("A, B C", "D", None)]
    assert res["invalid"] == [{"line": 2, "reason": "no source: write 'KPI, Source'"}]


def test_parse_tab_lines_handle_quotes():
    res = parse_paste('"GDP ""real""\tgrowth"\tIMF\t"US, yearly"')
    assert kpis(res) == [('GDP "real" growth', "IMF", "US, yearly")]
