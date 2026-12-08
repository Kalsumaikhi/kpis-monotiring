"""Connector contract: download one raw file, parse it into raw rows."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Protocol

import httpx

from app.core.canonical import RawRow


@dataclass
class IndicatorMeta:
    code: str
    name: str
    unit: str | None = None
    description: str | None = None


@dataclass
class ParseResult:
    rows: Iterable[RawRow]
    complete: bool
    indicators: list[IndicatorMeta]
    vintage: str | None = None
    warnings: list[str] = field(default_factory=list)
    # Indicators whose rows are stored silently this run (no counts, no changes).
    baseline_indicators: list[str] = field(default_factory=list)
    # Curated connectors (connectors/curated.py): the series the raw file was fetched for.
    series: list[str] | None = None
    # Curated connectors: {series id: reason} for the series that failed on their own in an
    # otherwise complete parse (set by curated.apply_series_failures; None otherwise). The
    # pipeline then diffs every other series fully and leaves the rows of these alone.
    failed_series: dict[str, str] | None = None
    # The "incomplete: ..." warning apply_series_failures put first (replaced on a merge).
    series_warning: str | None = None
    # Parts of a source released on their own schedule (UNDP HDR's MPI table):
    # {part: (edition, [indicator codes])}, for the parts present in this parse. When a part's
    # edition differs from the one stored for the source (or none is stored: the previous
    # applied runs had no rows of it), its indicators are stored as a silent baseline this
    # run. A part absent from the parse keeps its stored edition (its rows are kept too).
    part_vintages: dict[str, tuple[str, list[str]]] = field(default_factory=dict)


class KeyFailure(Exception):
    """Raised by a connector's exchange_key for a key problem; str(e) becomes the run error as
    is, so it must hold no secret (for a wrong key: "key rejected (HTTP <code>)")."""


class KeyRejected(Exception):
    """Raised by a keyed connector whose API rejects the key with a status other than
    401/403 (FRED answers 400). Only the status is carried; the pipeline reports it as
    "key rejected (HTTP <status>)" when the request carried the key."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class Connector(Protocol):
    slug: str
    name: str
    area: str
    access: str
    raw_suffix: str  # required: extension of the single raw file, e.g. ".zip"
    # Optional: `credential_hosts: tuple[str, ...] = ()`. Lowercase hostnames the connector
    # may send a stored key to. When the source has a key (Source.credential_id) the pipeline
    # adds it, via an httpx request hook on the client passed to download(), to https requests
    # (including redirect hops) whose host is listed; other hosts and http never get it.
    # Absent or empty means the source does not support keys and a stored key is ignored.
    # A connector that declares credential_hosts must never log, raise, or write into its raw
    # file the raw text of an httpx exception, an httpx.Request/Response repr, or a request
    # URL (str(request.url), response.url): once the hook has run they carry the key (a
    # query key in the URL, a header key in the request). Log or raise with
    # type(e).__name__ and a status code instead. The pipeline scrubs run.error and the raw
    # file as a backstop, but logs and anything else the connector emits are not scrubbed.
    # Request extension `kpi_key_reject_exempt` (True): a 401/403 on that request does not
    # make the run "key rejected" (the key is still sent to a listed host). Only for optional
    # side requests whose failure must not judge the key, such as UCDP's newer-release probe;
    # never for a data request, whose 401/403 must stay key_rejected.
    # Optional: `requires_key: bool = False`. True for a source that must never be fetched
    # anonymously (its terms or API need the user's key): with no key set the run fails before
    # any request with pipeline.NEEDS_KEY. Set it together with credential_hosts.
    # Optional: `requires_licence: bool = False`. True for a source whose full ingest needs the
    # user's own licence or permission (SIPRI's fair-use limit, WHR's unlicensed data):
    # sync_sources creates its row disabled, and the API reports needs_licence while it stays
    # disabled. An existing row's enabled flag is never changed.
    # Optional: `exchange_key(client, cred) -> credentials.Credential` for a key that must be
    # traded for a short-lived token first (ACLED's OAuth password grant). The pipeline calls it
    # after loading the key, before download, on a client without key hooks that refuses any
    # request that is not https to a credential_hosts host. It must return a header, query or
    # basic Credential; the hooks then send it (only to credential_hosts), and both secrets are
    # scrubbed from the raw file, run errors and warnings. Raise KeyFailure for a missing or
    # rejected key; any other exception fails the run as "key exchange failed (<type>)".
    # Optional: `takes_config: bool = False`: download is called with `config=` (a copy of
    # Source.config), e.g. for a dataset version the user picked.
    # Optional: `default_cron: str`: the schedule a new sources row gets (sync_sources); an
    # existing row keeps its own.
    # Optional: `attribution_needs_vintage: bool = False`: the dashboard shows the attribution
    # with the latest applied run's vintage, as "<attribution> (<vintage>)".
    # Optional: `baseline_on_new_vintage: bool = False`: for a source whose releases restate
    # past values (a new data version revises the whole back series). When the parsed vintage
    # is not None and differs from the vintage of the source's previous applied run (ok,
    # no_change or baseline), the run is stored as a silent baseline: no changes, no change
    # alerts, the warning "new release <vintage>: values restated, stored as a baseline", and
    # the usual guard against a short fetch (deletions over the safety limit are skipped).
    # Per run only: Source.needs_baseline is not touched. Not applied with force_hold.
    # Optional: `DEFAULT_SERIES: tuple[str, ...]` makes the connector a curated portal whose
    # download takes `series=`; see app/connectors/curated.py for that contract.

    def download(self, client: httpx.Client, dest: Path) -> None:
        """Write exactly one raw file at `dest`."""

    def parse(self, raw: Path) -> ParseResult: ...
