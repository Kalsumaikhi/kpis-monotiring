"""World Bank World Development Indicators (WDI) bulk CSV connector.

Verified 2026-11-24:
- https://databank.worldbank.org/data/download/WDI_CSV.zip redirects (301) to
  https://databankfiles.worldbank.org/public/ddpext_download/WDI_CSV.zip (~282 MB), which is
  the URL used here (redirects are followed anyway).
- WDI data is published under CC BY 4.0; bulk download is the intended access path.
- Zip members: WDICSV.csv (data), WDISeries.csv (indicator metadata), WDICountry.csv,
  WDIcountry-series.csv, WDIfootnote.csv, WDIseries-time.csv. Only the first two are read.
- Both CSVs are UTF-8 with a BOM and CRLF line endings.
- WDICSV.csv header: Country Name, Country Code, Indicator Name, Indicator Code, 1960 ... 2025
  (one column per year; empty cell = no value).
- WDISeries.csv header starts: Series Code, Topic, Indicator Name, Short definition,
  Long definition, Unit of measure, ... (Unit of measure is mostly empty).
Aggregates and regions (e.g. AFE, WLD) are kept as-is.

Catalogue search (Claude assistant; connectors/search.py), verified live 2026-12-08:
``GET https://api.worldbank.org/v2/sources/2/concepts/series/search/<query>?format=json``
(source 2 = WDI) answers ``{total, source: [{concept: [{id: "Series", variable: [{id,
metatype: [{id, value}]}]}]}]}``. Each variable carries only the metadata fields that
matched, so a series whose name did not match has no ``IndicatorName``; those are left out.
A query with no match answers HTTP 200 with an XML ``<wb:error>`` "Data not found." (seen
2026-12-09); that is read as no results. (``/v2/sources/2/search/<q>`` also matches
footnotes: about 500 KB per query.) There is no check: WDI is a whole-dataset source.
"""

from __future__ import annotations

import zipfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import httpx
import pandas as pd

from app.core.canonical import RawRow
from app.connectors import search as lookup
from app.connectors.base import IndicatorMeta, ParseResult

SEARCH = "https://api.worldbank.org/v2/sources/2/concepts/series/search"
URL = "https://databankfiles.worldbank.org/public/ddpext_download/WDI_CSV.zip"
DATA_FILE = "WDICSV.csv"
SERIES_FILE = "WDISeries.csv"
ID_COLS = ["Country Name", "Country Code", "Indicator Name", "Indicator Code"]
SERIES_COLS = ["Series Code", "Indicator Name"]
CHUNKSIZE = 5_000


def _clean(v) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


class WorldBankWDI:
    slug = "worldbank-wdi"
    attribution = "Source: World Bank, World Development Indicators (CC BY 4.0)"
    name = "World Bank WDI"
    area = "economic"
    access = "api"
    raw_suffix = ".zip"

    def search(self, client: httpx.Client, query: str, key=None) -> list[dict]:
        q = " ".join(lookup.words(query))
        def load() -> list:  # validated before it is cached
            resp = lookup.get(client, f"{SEARCH}/{quote(q, safe='')}", params={"format": "json"})
            if resp.status_code == 200 and resp.content.lstrip().startswith(b"<") \
                    and b'key="Data not found."' in resp.content:
                return []  # no match: the API answers 200 with an XML error (2026-12-09)
            source = lookup.json_body(resp, dict).get("source")
            if not isinstance(source, list):
                raise ValueError("World Bank answer without a source list")
            return source

        out = []
        for src in _dicts(lookup.cached(("worldbank-wdi", q), lookup.CATALOGUE_TTL, load)):
            for concept in _dicts(src.get("concept")):
                if concept.get("id") != "Series":
                    continue
                for v in _dicts(concept.get("variable")):
                    meta = {m.get("id"): m.get("value") for m in _dicts(v.get("metatype"))}
                    if isinstance(v.get("id"), str) and isinstance(meta.get("IndicatorName"), str):
                        out.append(lookup.entry(v["id"], meta["IndicatorName"],
                                                meta.get("Unitofmeasure")))
        return out[:lookup.MAX_RESULTS]

    def download(self, client: httpx.Client, dest: Path) -> None:
        with client.stream("GET", URL, follow_redirects=True) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in resp.iter_bytes(1 << 20):
                    f.write(chunk)

    def parse(self, raw: Path) -> ParseResult:
        with zipfile.ZipFile(raw) as z:
            bad = z.testzip()
            if bad is not None:
                raise ValueError(f"corrupt member in WDI zip: {bad}")
            names = set(z.namelist())
            for n in (DATA_FILE, SERIES_FILE):
                if n not in names:
                    raise ValueError(f"WDI zip lacks {n}")
            with z.open(DATA_FILE) as f:
                header = pd.read_csv(f, encoding="utf-8-sig", nrows=0).columns.tolist()
            years = [c for c in header if c.isdigit()]
            missing = [c for c in ID_COLS if c not in header]
            if missing or not years:
                raise ValueError(f"WDI data CSV missing columns: {missing or 'year columns'}")
            with z.open(SERIES_FILE) as f:
                series = pd.read_csv(f, encoding="utf-8-sig", dtype=str)
            miss = [c for c in SERIES_COLS if c not in series.columns]
            if miss:
                raise ValueError(f"WDI series CSV missing columns: {miss}")
        indicators = [
            IndicatorMeta(
                code=r["Series Code"],
                name=r["Indicator Name"],
                unit=_clean(r.get("Unit of measure")),
                description=_clean(r.get("Short definition")) or _clean(r.get("Long definition")),
            )
            for r in series.to_dict("records")
        ]
        return ParseResult(
            rows=self._rows(raw, years), complete=True, indicators=indicators, vintage=None
        )

    def _rows(self, raw: Path, years: list[str]) -> Iterator[RawRow]:
        with zipfile.ZipFile(raw) as z, z.open(DATA_FILE) as f:
            reader = pd.read_csv(
                f,
                encoding="utf-8-sig",
                dtype=str,
                usecols=["Country Code", "Indicator Code", *years],
                chunksize=CHUNKSIZE,
            )
            for chunk in reader:
                long = chunk.melt(
                    id_vars=["Country Code", "Indicator Code"],
                    value_vars=years,
                    var_name="year",
                    value_name="value",
                ).dropna(subset=["value"])
                for country, indicator, year, value in long.itertuples(index=False):
                    yield RawRow(
                        dataset="WDI",
                        indicator=indicator,
                        country=country,
                        period=year,
                        value=value,
                    )
