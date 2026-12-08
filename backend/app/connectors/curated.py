"""Curated series lists for the large portals (spec §3 tracking depth, Plan 3b Task 1).

A portal connector (FRED, OECD, UNCTAD, WHO GHO, OWID, ...) tracks a list of series ids that
the user can edit in Settings. The contract for such a connector:

- It declares ``DEFAULT_SERIES: tuple[str, ...]``, the starting list. Declaring it is what
  makes a connector "curated": the pipeline then calls
  ``download(client, dest, series=[...])`` with the source's current list (see
  ``curated_series``) instead of ``download(client, dest)``, and ``PATCH /api/sources/{slug}``
  accepts ``{"series": [...]}`` (``null`` resets to the defaults).
- ``download`` writes the requested list into the raw file, and ``parse`` reads it back from
  there: parse depends only on the raw file (approve and re-parse use it too).
- Every row's ``RawRow.dataset`` is the id of the series it came from. Indicator codes belong
  to one series only (prefix them with the series id when a portal reuses codes across
  datasets). The pipeline relies on both: a series fetched for the first time (not in
  ``config["series_seen"]``) is a silent baseline, by putting its indicators in
  ``baseline_indicators``; removing a series deletes its data_points by dataset.
- ``parse`` sets ``ParseResult.series`` to the requested list (``apply_series_failures``
  does it). As a backstop the pipeline drops staged rows of series no longer in the list (a
  re-parse of an old raw file must not bring a removed series back), and when the parse says
  it is complete but a requested series has no rows, it records that series as failed with
  the reason "no rows", so a silently empty answer never reads as removals.
- A series that fails on its own (HTTP 404, an unknown id, an empty or malformed answer)
  is recorded in the raw file and passed to ``apply_series_failures`` at the end of parse:
  the run is incomplete, not failed: that series' stored rows are left alone (never
  removed), while every other series diffs fully, removals included, under the usual removal
  guard (``failed_series`` / ``diff_scope``). When every series failed it raises, so the run
  fails. A 401/403 on a keyed request fails the whole run as "key rejected" in the
  pipeline whatever the connector does; don't treat it as a per-series failure.
- Keyed portals also declare ``credential_hosts`` (base.py) and ``requires_key = True``:
  without a key the run fails before any request with ``pipeline.NEEDS_KEY``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.connectors.base import ParseResult

MAX_SERIES = 500
MAX_ID_LEN = 200
_PRINTABLE = re.compile(r"[\x20-\x7e]+")
_URL = re.compile(r"https?://\S+")
_SHOWN = 10  # failed ids listed in the warning
_REASON_LEN = 80


class AllSeriesFailed(ValueError):
    """Every requested series failed: the run fails (it is not just incomplete)."""


def supports_series(connector: Any) -> bool:
    """Whether the connector tracks an editable series list (declares DEFAULT_SERIES)."""
    return getattr(connector, "DEFAULT_SERIES", None) is not None


def curated_series(source_or_config: Any, default: Sequence[str]) -> list[str]:
    """The series to fetch: ``config["series"]`` when set, else ``default``.

    Takes a Source row or its config dict (or None)."""
    config = getattr(source_or_config, "config", source_or_config) or {}
    series = config.get("series")
    return list(series) if series else list(default)


def validate_series(ids: Any) -> list[str]:
    """Check a user-supplied list; returns it de-duplicated (order kept). ValueError says why."""
    if not isinstance(ids, list):
        raise ValueError("series must be a list of ids")
    if not ids:
        raise ValueError("series needs at least one id (send null to reset to the defaults)")
    if len(ids) > MAX_SERIES:
        raise ValueError(f"at most {MAX_SERIES} series")
    out: list[str] = []
    seen: set[str] = set()
    for i in ids:
        if not isinstance(i, str):
            raise ValueError("each series id must be text")
        if not 1 <= len(i) <= MAX_ID_LEN:
            raise ValueError(f"each series id must be 1-{MAX_ID_LEN} characters")
        if not _PRINTABLE.fullmatch(i):
            raise ValueError(f"series id {i[:40]!r} must be printable ASCII")
        if i != i.strip():
            raise ValueError(f"series id {i[:40]!r} has leading or trailing spaces")
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def _safe_reason(reason: str) -> str:
    reason = _URL.sub("<url>", str(reason)).strip()
    return reason[:_REASON_LEN] + ("…" if len(reason) > _REASON_LEN else "")


def apply_series_failures(result: ParseResult, failed: Mapping[str, str],
                          requested: Sequence[str]) -> ParseResult:
    """Record the series that failed on their own on a parse result, in place.

    ``failed`` maps a series id to a short reason such as ``"HTTP 404"`` or
    ``"unknown id"`` (never exception text or a URL; URLs are redacted and reasons cut as a
    backstop). ``requested`` is the series list the raw file was fetched for.

    No failures: the result is returned unchanged. Some: ``complete`` becomes False and one
    warning ``"incomplete: N of M series failed: ID (reason), ..."`` goes first. If the parse
    was otherwise complete, ``failed_series`` records them: the pipeline then removes nothing
    of those series but diffs the others fully (removals scoped per series). On a parse that
    was already incomplete, nothing is removed at all. All of them failed: raises
    ``AllSeriesFailed``, which fails the run. A second call (the pipeline's backstop) merges
    its failures into the first one's, with one warning.
    """
    if result.series is None:
        result.series = list(requested)
    if not failed:
        return result
    scoped = result.complete or result.failed_series is not None
    merged = {**(result.failed_series or {}), **failed}
    shown = ", ".join(f"{s} ({_safe_reason(r)})" for s, r in list(merged.items())[:_SHOWN])
    if len(merged) > _SHOWN:
        shown += ", …"
    total = len(set(requested) | set(merged))
    if set(merged) >= set(requested):
        raise AllSeriesFailed(f"all {total} series failed: {shown}")
    result.complete = False
    if scoped:
        result.failed_series = merged
    warning = f"incomplete: {len(merged)} of {total} series failed: {shown}"
    if result.series_warning in result.warnings:
        result.warnings[result.warnings.index(result.series_warning)] = warning
    else:
        result.warnings.insert(0, warning)
    result.series_warning = warning
    return result


def diff_scope(result: ParseResult) -> tuple[bool, list[str]]:
    """(complete, failed datasets) to diff a parse with: a parse whose only gap is series that
    failed on their own diffs as complete, with those series' rows left alone."""
    if result.failed_series is not None:
        return True, sorted(result.failed_series)
    return result.complete, []


# --- pipeline and API helpers (the source lock is held by the caller) -------------------------

def seen_series(session: Session, source) -> list[str]:
    """``config["series_seen"]``; when it was never written, the datasets already stored."""
    seen = (source.config or {}).get("series_seen")
    if seen is not None:
        return list(seen)
    from app.models import DataPoint

    return sorted(session.scalars(
        select(DataPoint.dataset).where(DataPoint.source_id == source.id).distinct()))


def check_staged_series(session: Session, result: ParseResult, current: Sequence[str]) -> None:
    """Backstop after staging: drop rows of series not in ``current`` (the source's list now),
    then, if the parse is complete apart from series that failed on their own, mark each
    other series of ``current`` that has no rows as failed ("no rows") through
    ``apply_series_failures`` (merged into the same warning; raises when none has rows)."""
    session.execute(text("DELETE FROM staging WHERE NOT (dataset = ANY(CAST(:cur AS text[])))"),
                    {"cur": list(current)})
    if not result.complete and result.failed_series is None:
        return  # an incomplete parse: nothing is removed anyway
    # Every series of the current list, not only those the raw file asked for: a stale
    # --from-raw re-parse of a file fetched before a series was added must not read that
    # series' stored rows as removed.
    requested = list(current)
    have = set(session.scalars(text("SELECT DISTINCT dataset FROM staging")))
    known = result.failed_series or {}
    apply_series_failures(result, {s: "no rows" for s in requested
                                   if s not in have and s not in known}, requested)


def staged_baseline(session: Session, seen: Sequence[str]) -> tuple[list[str], list[str]]:
    """From the staged rows of this run: (indicators of series not seen before, which go in
    baseline_indicators; every series that has rows)."""
    staged = session.execute(text("SELECT DISTINCT dataset, indicator FROM staging")).all()
    seen_set = set(seen)
    new_indicators = sorted({i for d, i in staged if d not in seen_set})
    return new_indicators, sorted({d for d, _ in staged})


def mark_seen(source, seen: Sequence[str], staged: Sequence[str], current: Sequence[str]) -> None:
    """Add the series that produced rows to ``config["series_seen"]``, keeping only those in
    the current list (caller commits)."""
    keep = (set(seen) | set(staged)) & set(current)
    source.config = {**(source.config or {}), "series_seen": sorted(keep)}


def set_series(session: Session, source, series: list[str] | None,
               default: Sequence[str]) -> list[str]:
    """Store the list (None: back to the defaults); drop the data of removed series silently,
    as for a disabled KPI. Returns the series removed. The caller commits."""
    from app.models import DataPoint

    before = curated_series(source, default)
    config = dict(source.config or {})
    if series is None:
        config.pop("series", None)
    else:
        config["series"] = list(series)
    after = curated_series(config, default)
    removed = [s for s in before if s not in after]
    if removed:
        session.execute(delete(DataPoint).where(
            DataPoint.source_id == source.id, DataPoint.dataset.in_(removed)))
        if "series_seen" in config:
            config["series_seen"] = [s for s in config["series_seen"] if s not in removed]
    source.config = config
    return removed
