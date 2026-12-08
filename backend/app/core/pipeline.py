"""Run orchestration: download, parse, diff, guard, apply, notify.

stage_rows, compute_diff and apply_diff share one transaction (staging is a
TEMP table ON COMMIT DROP), so nothing commits between them.
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Protocol

import httpx
from sqlalchemy import Engine, case, delete, func, select, text, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app import credentials as creds
from app.connectors import curated
from app.connectors.base import IndicatorMeta, KeyFailure, KeyRejected
from app.connectors.registry import resolve_connector
from app.core import raw_store, rollup
from app.core.canonical import to_canonical
from app.core.diff import DiffResult, apply_diff, compute_diff, record_pending, stage_rows
from app.models import Change, DataPoint, PendingChange, Run, Source, WatchTarget

log = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]


class Notifier(Protocol):
    def notify_run(
        self, run: Run, source: Source, top_indicators: list[tuple[str, int]], streak: int,
        extras: dict | None = None,
    ) -> None: ...


class SourceBusyError(Exception):
    """Another run of this source holds the per-source advisory lock."""


class RunNotQueuedError(Exception):
    """The queued run was claimed elsewhere (or is not queued) before we could claim it."""


LOCK_NAMESPACE = 7421  # first key of pg_try_advisory_lock(int, int); second key is source_id


def _acquire_source_lock(session: Session, source_id: int) -> Callable[[], None]:
    """Session-level advisory lock on a dedicated connection; returns the release function.

    If the session is bound to an Engine, a fresh autocommit connection is used so the
    lock outlives the session's own transactions. If it is bound to a Connection (tests),
    that connection is reused.
    """
    bind = session.get_bind()
    own = isinstance(bind, Engine)
    conn = bind.connect().execution_options(isolation_level="AUTOCOMMIT") if own else bind
    params = {"ns": LOCK_NAMESPACE, "sid": source_id}
    try:
        got = conn.execute(text("SELECT pg_try_advisory_lock(:ns, :sid)"), params).scalar()
    except Exception:
        if own:
            conn.close()
        raise
    if not got:
        if own:
            conn.close()
        raise SourceBusyError(f"source {source_id} is busy")

    def release() -> None:
        try:
            conn.execute(text("SELECT pg_advisory_unlock(:ns, :sid)"), params)
        except Exception:  # noqa: BLE001 - a dead connection has dropped the lock anyway
            log.exception("advisory unlock failed for source %s", source_id)
        finally:
            if own:
                conn.close()

    return release


_URL = re.compile(r"https?://\S+")


def _safe_error(e: Exception, truncate: bool = True) -> str:
    """Error text for storage: URLs (which may embed secrets) redacted, truncated. An HTTP
    status error is reduced to its type and status code: its text quotes the request URL."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"{type(e).__name__} (HTTP {e.response.status_code})"
    msg = _URL.sub("<url>", f"{type(e).__name__}: {e}")  # redact, then truncate
    return msg[:2000] if truncate else msg


def _safe_prune(session: Session, source_id: int) -> None:
    try:
        raw_store.prune(session, source_id, get_settings().raw_retention_runs)
    except Exception:  # noqa: BLE001 - housekeeping must not change the run outcome
        log.exception("raw prune failed for source %s", source_id)
        session.rollback()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_rows(rows: Iterable):
    for r in rows:
        c = to_canonical(r)
        if c is not None:
            yield c


def _upsert_indicators(session: Session, source_id: int, metas: list[IndicatorMeta]) -> None:
    # indicators.first_seen_at defaults to now() on insert and is never updated.
    for m in metas:
        session.execute(
            text(
                """
                INSERT INTO indicators (source_id, code, name, unit, description)
                VALUES (:sid, :code, :name, :unit, :description)
                ON CONFLICT (source_id, code) DO UPDATE
                SET name = EXCLUDED.name, unit = EXCLUDED.unit,
                    description = EXCLUDED.description
                """
            ),
            {"sid": source_id, "code": m.code, "name": m.name, "unit": m.unit,
             "description": m.description},
        )


def _streak(session: Session, run: Run) -> int:
    """Consecutive failed runs up to this one. A "needs a key" run is not a fetch failure: it
    has no streak itself and is skipped when counting the others."""
    if run.status == "failed" and run.error == NEEDS_KEY:
        return 0
    rows = session.execute(
        select(Run.status, Run.error)
        .where(Run.source_id == run.source_id, Run.id <= run.id)
        .order_by(Run.id.desc())
    )
    n = 0
    for status, error in rows:
        if status != "failed":
            break
        if error != NEEDS_KEY:
            n += 1
    return n


def _repeat_needs_key(session: Session, run: Run) -> bool:
    """A "needs a key" failure alerts once: not again while the previous finished run of the
    source failed the same way (the _incomplete_note pattern)."""
    if run.status != "failed" or run.error != NEEDS_KEY:
        return False
    prev = session.execute(
        select(Run.status, Run.error)
        .where(Run.source_id == run.source_id, Run.id < run.id, Run.status.not_in(_NOT_FINISHED))
        .order_by(Run.id.desc())
        .limit(1)
    ).first()
    return prev is not None and prev.status == "failed" and prev.error == NEEDS_KEY


def _top_indicators(session: Session, run: Run) -> list[tuple[str, int]]:
    if run.status != "ok":
        return []
    rows = session.execute(
        select(Change.indicator, func.count().label("n"))
        .where(Change.run_id == run.id)
        .group_by(Change.indicator)
        .order_by(func.count().desc(), Change.indicator)
        .limit(5)
    ).all()
    return [(i, n) for i, n in rows]


_NOT_FINISHED = ("queued", "running", "approve_queued", "superseded")
_INCOMPLETE = "incomplete:"


def _without_skip_marker(error: str | None) -> str:
    """run.error without its leading baseline markers: the skipped-deletions marker (always
    first) and the new-release note (baseline_on_new_vintage), in any number; see run_source.
    What is left starts with the parse's own warnings, e.g. "incomplete: ..."."""
    error = error or ""
    while error.startswith((SKIPPED_DELETIONS, NEW_RELEASE)):
        _, _, error = error.partition("; ")
    return error


def is_incomplete(error: str | None) -> bool:
    """Whether a run error marks an incomplete fetch, past any leading baseline markers (the
    one rule the Incomplete badge and the Mattermost note share)."""
    return _without_skip_marker(error).startswith(_INCOMPLETE)


def _incomplete_note(session: Session, run: Run) -> str | None:
    """The run's warning when it became incomplete (the previous finished run was not)."""
    error = _without_skip_marker(run.error)
    if run.status not in ("ok", "no_change", "baseline") or not error.startswith(_INCOMPLETE):
        return None
    prev_error = session.execute(
        select(Run.error)
        .where(Run.source_id == run.source_id, Run.id < run.id, Run.status.not_in(_NOT_FINISHED))
        .order_by(Run.id.desc())
        .limit(1)
    ).first()
    if prev_error is not None and _without_skip_marker(prev_error[0]).startswith(_INCOMPLETE):
        return None
    return error[len(_INCOMPLETE):].strip()


def _notify_extras(session: Session, run: Run) -> dict:
    from app.connectors.watch.excerpt import page_excerpt

    extras: dict = {"page_kpis": [], "excerpt": None, "incomplete_note": _incomplete_note(session, run)}
    if run.status != "ok":
        return extras
    page = list(session.scalars(
        select(Change.indicator).where(Change.run_id == run.id, Change.dataset == "page")
        .distinct()
    ))
    order = {n: i for i, n in enumerate(session.scalars(  # target order, not alphabetical
        select(WatchTarget.kpi_name).where(WatchTarget.source_id == run.source_id)
        .order_by(WatchTarget.id)
    ))}
    page.sort(key=lambda n: (order.get(n, len(order)), n))
    if page:
        extras["page_kpis"] = page
        extras["excerpt"] = page_excerpt(session, run.source_id, page[0], run.id)
        counts = dict(session.execute(
            select(Change.change_type, func.count())
            .where(Change.run_id == run.id, Change.dataset != "page")
            .group_by(Change.change_type)
        ).all())
        extras["api_counts"] = (counts.get("added", 0), counts.get("altered", 0),
                                counts.get("removed", 0))
    return extras


def _notify(session: Session, run: Run, notifier, connector=None) -> None:
    """Send the run's message. `connector` (run_source only) may add extras through an
    optional notify_extras(session, run) hook, e.g. logins that now need a sign-in; they
    are taken whatever the run's final status."""
    hook = getattr(connector, "notify_extras", None)
    if notifier is None or _repeat_needs_key(session, run):
        return
    try:
        source = session.get(Source, run.source_id)
        extras = _notify_extras(session, run)
        if hook is not None:
            extras.update(hook(session, run))
        top = _top_indicators(session, run)
        if extras["page_kpis"]:
            top = [(i, n) for i, n in top if i not in extras["page_kpis"]]
        notifier.notify_run(run, source, top, _streak(session, run), extras=extras)
    except Exception as e:  # noqa: BLE001 - notifier problems must not fail the run
        log.error("notifier failed for run %s: %s", run.id, _safe_error(e))
        session.rollback()
        session.execute(
            update(Run).where(Run.id == run.id).values(notify_error=_safe_error(e))
        )
        session.commit()
        session.refresh(run)
        failed_hook = getattr(connector, "notify_failed", None)
        if failed_hook is not None:
            try:
                failed_hook(session, run)
            except Exception as e2:  # noqa: BLE001
                log.error("notify_failed hook failed for run %s: %s", run.id, _safe_error(e2))
                session.rollback()


def _detach(session: Session, run: Run) -> Run:
    """Load all attributes, then detach so the caller can read the run after close."""
    session.refresh(run)
    session.expunge(run)
    return run


def _fail(session: Session, run_id: int, e: Exception, cred=None, message: str | None = None,
          sent=None) -> Run:
    session.rollback()
    run = session.get(Run, run_id)
    run.status = "failed"
    # Redact first, then truncate: a cut must never leave part of a secret behind.
    error = message if message is not None else _safe_error(e, truncate=False)
    error = creds.redact(error, cred)
    if sent is not None and sent is not cred:  # an exchanged token (base.py exchange_key)
        error = creds.redact(error, sent)
    run.error = error[:2000]
    run.finished_at = _now()
    session.commit()
    return run


HELD_STATUSES = ("suspect_pending", "approve_queued")


def _supersede_held(session: Session, source_id: int, before_id: int | None = None,
                    except_id: int | None = None, reason: str = "a newer run") -> None:
    """Mark older held runs superseded and drop their pending changes."""
    q = update(Run).where(Run.source_id == source_id, Run.status.in_(HELD_STATUSES))
    if before_id is not None:
        q = q.where(Run.id < before_id)
    if except_id is not None:
        q = q.where(Run.id != except_id)
    # CASE reads the pre-update status, so the message says whether an approval was lost.
    msg = case(
        (Run.status == "approve_queued",
         f"superseded by {reason} before the approval was applied"),
        else_=f"superseded by {reason}",
    )
    ids = session.execute(
        q.values(status="superseded", error=msg).returning(Run.id)
    ).scalars().all()
    if ids:
        session.execute(delete(PendingChange).where(PendingChange.run_id.in_(ids)))


def _finish(session: Session, run: Run, status: str, diff: DiffResult, metas, vintage, warnings=None) -> None:
    run.status = status
    run.rows_total = diff.total
    run.added, run.altered, run.removed = diff.added, diff.altered, diff.removed
    run.vintage = vintage
    if warnings:
        run.error = "; ".join(warnings)[:2000]
    run.finished_at = _now()
    if status != "suspect_pending":
        # Metadata of an unapproved (held) file must not reach the indicators table.
        _upsert_indicators(session, run.source_id, metas)
        if status == "ok":
            rollup.refresh_rollup(session, run.id)  # same transaction as the applied changes
        # Newer good data makes any earlier held run stale: approving it would re-apply old removals.
        _supersede_held(session, run.source_id, before_id=run.id)
    session.commit()
    _safe_prune(session, run.source_id)


def _after_run(session: Session, connector, run: Run) -> None:
    """Optional connector hook for non-failed runs; its failure never fails the run."""
    hook = getattr(connector, "after_run", None)
    if hook is None:
        return
    try:
        hook(session, run)
    except Exception as e:  # noqa: BLE001
        log.error("after_run failed for run %s: %s", run.id, _safe_error(e))
        session.rollback()


def _on_failed(session: Session, connector, run: Run) -> None:
    """Optional connector hook for failed runs that have a raw file; never raises."""
    hook = getattr(connector, "on_failed", None)
    if hook is None:
        return
    try:
        hook(session, run)
    except Exception as e:  # noqa: BLE001
        log.error("on_failed failed for run %s: %s", run.id, _safe_error(e))
        session.rollback()


class _KeyFailure(Exception):
    """A key problem; str(e) is the run error, stored as is."""


KEY_REJECT_EXEMPT = "kpi_key_reject_exempt"  # request extension, see base.py


class _KeyState:
    """Per-run key bookkeeping shared with the httpx hooks."""

    def __init__(self, cred: creds.Credential, hosts: tuple[str, ...]):
        self.cred = cred
        self.hosts = {h.lower() for h in hosts}
        self.rejected: int | None = None
        self.sent = False

    def on_request(self, request: httpx.Request) -> None:
        # Called for every hop. httpx copies earlier headers onto redirect requests, so an
        # ineligible hop (other host, or http) must have our key removed, not just not added.
        request.extensions = {**request.extensions, "kpi_keyed": False}
        url, headers = creds.apply(self.cred, str(request.url), {})
        if request.url.scheme == "https" and request.url.host.lower() in self.hosts:
            if url != str(request.url):
                request.url = httpx.URL(url)
            for k, v in headers.items():
                request.headers[k] = v
            request.extensions["kpi_keyed"] = True
            self.sent = True
            return
        for k, v in headers.items():  # strip only what carries our secret
            if request.headers.get(k) == v:
                del request.headers[k]
        stripped = creds.strip_query_secret(self.cred, str(request.url))
        if stripped != str(request.url):
            request.url = httpx.URL(stripped)

    def on_response(self, response: httpx.Response) -> None:
        if response.request.extensions.get(KEY_REJECT_EXEMPT):
            return  # an optional side request (base.py): its 401/403 says nothing about the key
        if response.request.extensions.get("kpi_keyed") and response.status_code in (401, 403) \
                and self.rejected is None:
            self.rejected = response.status_code


def _key_hosts(connector) -> tuple[str, ...]:
    return tuple(getattr(connector, "credential_hosts", ()) or ())


def _load_key(session: Session, credential_id: int) -> creds.Credential:
    try:
        cred = creds.load(session, credential_id)
    except creds.KeyUnavailable as e:
        raise _KeyFailure(f"key unavailable ({e})") from None
    except KeyError:
        raise _KeyFailure("key unavailable (key not found)") from None
    if cred.kind == "login":  # never sent as a header/query value (it is a password)
        raise _KeyFailure("login keys are only used by KPIs")
    return cred


class _ExchangeRefused(Exception):
    """A key exchange tried to reach a host outside the connector's credential_hosts."""


SENDABLE_KINDS = ("header", "query", "basic")


def _exchange_key(connector, cred: creds.Credential) -> creds.Credential:
    """The credential to send: the stored one, or what the connector's exchange_key trades it
    for (see base.py). The exchange client only reaches https URLs on credential_hosts, and the
    result must be a header, query or basic key (never a login). A KeyFailure becomes the run's
    key error; any other failure a RuntimeError naming only the exception type."""
    exchange = getattr(connector, "exchange_key", None)
    if exchange is None:
        return cred
    hosts = {h.lower() for h in _key_hosts(connector)}

    def only_key_hosts(request: httpx.Request) -> None:
        if request.url.scheme != "https" or request.url.host.lower() not in hosts:
            raise _ExchangeRefused()

    try:
        with httpx.Client(timeout=60, follow_redirects=False, headers={"User-Agent": USER_AGENT},
                          event_hooks={"request": [only_key_hosts]}) as client:
            sent = exchange(client, cred)
    except KeyFailure as e:
        raise _KeyFailure(str(e)) from None
    except _ExchangeRefused:
        raise RuntimeError("key exchange refused a request outside the source's key hosts") \
            from None
    except Exception as e:  # noqa: BLE001 - its text may hold the secret
        raise RuntimeError(f"key exchange failed ({type(e).__name__})") from None
    if not isinstance(sent, creds.Credential) or sent.kind not in SENDABLE_KINDS \
            or not sent.secret:
        raise RuntimeError("key exchange returned an unusable key")
    return sent


def _record_key_use(session: Session, credential_id: int | None, error: str | None) -> None:
    if credential_id is None:
        return
    try:
        creds.mark_used(session, credential_id, error)
    except Exception:  # noqa: BLE001 - bookkeeping must not change the run outcome
        log.warning("could not record use of key %s", credential_id)


def _scrub_raw(dest: Path, cred: creds.Credential) -> None:
    """Redact the secret from the raw file (and a leftover `.part`), if present."""
    for path in (dest, dest.with_name(dest.name + ".part")):
        try:
            if path.exists():
                data = path.read_bytes()
                clean = creds.redact_bytes(data, cred)
                if clean != data:
                    path.write_bytes(clean)
        except OSError:
            log.warning("could not scrub raw file %s; deleting it", path.name)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.error("could not delete unscrubbed raw file %s", path.name)


SKIPPED_DELETIONS = "key baseline skipped deletions"  # also read by the notifier
NEW_RELEASE = "new release"  # baseline_on_new_vintage warning prefix; read by the notifier
NEEDS_KEY = "needs a key: add one in Settings → Keys and pick it for this source"
# Project-wide default for every connector request; a connector header of its own wins.
USER_AGENT = "KPI-Monitor/1.0"


def _had_keyed_run(session: Session, source_id: int, run_id: int) -> bool:
    """Whether an earlier successful run of the source was fetched with its key."""
    return bool(session.scalar(select(
        select(Run.id).where(Run.source_id == source_id, Run.id < run_id, Run.keyed.is_(True),
                             Run.status.in_(("ok", "no_change", "baseline"))).exists())))


def _series_baseline(session: Session, connector, source_id: int, parsed):
    """For a curated connector (see connectors/curated.py), after staging and before the diff:
    run the series backstop (rows of series no longer listed are dropped; a requested series
    with no rows in a complete parse makes it incomplete, in place), then add the indicators
    of series fetched for the first time to the silent-baseline list. Returns that list and a
    function that records the staged series as seen (call it only when data is applied,
    before the commit), or None for other connectors. Called with release=True (a new-release
    baseline), it keeps only the series staged now: a series that failed in the release run
    still holds the old release's values, so its next successful fetch must be a silent
    baseline (the new-series path), not alerts for its restated history."""
    excl = list(parsed.baseline_indicators)
    if not curated.supports_series(connector):
        return excl, None
    source = session.get(Source, source_id)
    current = curated.curated_series(source, connector.DEFAULT_SERIES)
    curated.check_staged_series(session, parsed, current)
    seen = [s for s in curated.seen_series(session, source) if s in current]
    new_indicators, staged = curated.staged_baseline(session, seen)
    return [*excl, *new_indicators], \
        lambda release=False: curated.mark_seen(source, [] if release else seen, staged, current)


def _part_baseline(session: Session, source_id: int, parsed):
    """ParseResult.part_vintages (base.py): the indicators of parts whose edition differs from
    the one stored in Source.config["part_vintages"] (none stored included), to store silently,
    and a function that records the editions of the parts present (call it only when data is
    applied, before the commit; the source lock is held)."""
    parts = parsed.part_vintages or {}
    if not parts:
        return [], None
    source = session.get(Source, source_id)
    stored = dict((source.config or {}).get("part_vintages") or {})
    excl = [code for name, (edition, codes) in sorted(parts.items())
            if stored.get(name) != edition for code in codes]

    def record() -> None:
        merged = {**stored, **{name: edition for name, (edition, _) in parts.items()}}
        source.config = {**(source.config or {}), "part_vintages": merged}

    return excl, record


def _new_vintage(session: Session, connector, source_id: int, run_id: int,
                 vintage: str | None) -> bool:
    """baseline_on_new_vintage (base.py): whether this run's vintage differs from the one of
    the source's previous applied run. A source with no applied run (a first run, already a
    baseline) or no stored vintage is not a new release."""
    if not getattr(connector, "baseline_on_new_vintage", False) or vintage is None:
        return False
    prev = session.scalar(
        select(Run.vintage)
        .where(Run.source_id == source_id, Run.id < run_id,
               Run.status.in_(("ok", "no_change", "baseline")))
        .order_by(Run.id.desc()).limit(1))
    return prev is not None and prev != vintage


def _skipped_deletions_before(session: Session, source_id: int, run_id: int) -> bool:
    """Whether the source's previous applied run was a key baseline that skipped deletions
    under the current key: runs started before the flag was last set (an earlier key) don't
    count. Failed and held runs don't count, so a failure in between doesn't restart it."""
    q = (select(Run.error)
         .where(Run.source_id == source_id, Run.id < run_id,
                Run.status.in_(("ok", "no_change", "baseline"))))
    since = session.scalar(select(Source.needs_baseline_at).where(Source.id == source_id))
    if since is not None:
        q = q.where(Run.started_at >= since)
    error = session.scalar(q.order_by(Run.id.desc()).limit(1))
    parts = (error or "").split("; ")
    # A new-release baseline's skip (marker then the release note) is not a key baseline's:
    # it must not count, also in the legacy case with no needs_baseline_at to filter by.
    return parts[0].startswith(SKIPPED_DELETIONS) and not (
        len(parts) > 1 and parts[1].startswith(NEW_RELEASE))


def run_source(
    session_factory: SessionFactory,
    slug: str,
    trigger: str = "schedule",
    notifier: Notifier | None = None,
    run_id: int | None = None,
    force_hold: bool = False,
    from_raw: str | Path | None = None,
) -> Run:
    """Run one source. With run_id, reuse that queued Run row (keeping its trigger).

    from_raw: copy this file to the run's raw path instead of downloading.

    force_hold holds any run that has changes as suspect_pending (never a baseline).
    """
    settings = get_settings()
    session = session_factory()
    release = None
    try:
        connector = resolve_connector(session, slug)  # KeyError for unknown slug, before any row
        source = session.scalars(select(Source).where(Source.slug == slug)).one()
        release = _acquire_source_lock(session, source.id)  # SourceBusyError before any row
        if run_id is not None:
            claimed = session.execute(
                update(Run)
                .where(Run.id == run_id, Run.source_id == source.id, Run.status == "queued")
                .values(status="running", started_at=func.clock_timestamp())
            ).rowcount
            session.commit()
            if claimed == 0:
                raise RunNotQueuedError(f"run {run_id} is not a queued run of {slug}")
            run = session.get(Run, run_id)
        else:
            # The real start time (not the transaction's): compared with needs_baseline_at.
            run = Run(source_id=source.id, status="running", trigger=trigger,
                      started_at=func.clock_timestamp())
            session.add(run)
            session.commit()
        run_id = run.id
        # Read under the lock: a key change takes it too, so this stays true for the whole
        # run (see patch_source). Only a fetched run is the new key's baseline.
        session.refresh(source)
        key_id = source.credential_id if _key_hosts(connector) and from_raw is None else None
        if key_id is not None:
            run.keyed = True
            if not _had_keyed_run(session, source.id, run_id):
                # A key stored before the connector sent keys (M9), or a first keyed run:
                # keyed data is never diffed against data fetched without the key. The flag's
                # time is this run's start, so this run counts as the key's first baseline.
                source.needs_baseline = True
                source.needs_baseline_at = run.started_at
            session.commit()
        key_baseline = source.needs_baseline and from_raw is None and not force_hold
        series = (curated.curated_series(source, connector.DEFAULT_SERIES)
                  if curated.supports_series(connector) and from_raw is None else None)
        config = dict(source.config or {})  # for connectors with takes_config (base.py)

        cred = None
        state = None
        key_error: str | None = None
        try:
            if key_id is None and from_raw is None and getattr(connector, "requires_key", False):
                raise _KeyFailure(NEEDS_KEY)  # never an anonymous request (Plan 3b)
            suffix = connector.raw_suffix
            dest = raw_store.path_for(slug, run_id, suffix)
            run.raw_path = str(dest)
            session.commit()
            if from_raw is not None:
                if Path(from_raw).resolve() != dest.resolve():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(from_raw, dest)
            else:
                hooks: dict = {}
                if key_id is not None:
                    cred = _load_key(session, key_id)
                    # End the read transaction now: the session must not sit idle in a
                    # transaction during a long download (nothing below relies on it).
                    session.commit()
                    state = _KeyState(_exchange_key(connector, cred), _key_hosts(connector))
                    hooks = {"request": [state.on_request], "response": [state.on_response]}
                try:
                    with httpx.Client(timeout=60, follow_redirects=True, event_hooks=hooks,
                                      headers={"User-Agent": USER_AGENT}) as client:
                        kwargs: dict = {}
                        if series is not None:
                            kwargs["series"] = series
                        if getattr(connector, "takes_config", False):
                            kwargs["config"] = config  # read under the lock, before the run
                        connector.download(client, dest, **kwargs)
                except Exception as e:
                    if state is not None and state.rejected is not None:
                        raise _KeyFailure(f"key rejected (HTTP {state.rejected})") from None
                    if isinstance(e, KeyRejected) and state is not None and state.sent:
                        raise _KeyFailure(f"key rejected (HTTP {e.status})") from None
                    raise
                finally:  # the raw file must not hold the secret, whether or not download failed
                    if cred is not None:
                        _scrub_raw(dest, cred)
                    if state is not None and state.cred is not cred:
                        _scrub_raw(dest, state.cred)  # an exchanged token
                if state is not None and state.rejected is not None:
                    raise _KeyFailure(f"key rejected (HTTP {state.rejected})")
        except Exception as e:  # noqa: BLE001
            if isinstance(e, _KeyFailure):
                key_error = str(e)
            run = _fail(session, run_id, e, cred, message=key_error,
                        sent=state.cred if state is not None else None)
            if key_error is not None:  # an unrelated failure says nothing about the key
                _record_key_use(session, key_id, key_error)
            _on_failed(session, connector, run)
            _notify(session, run, notifier, connector)
            return _detach(session, run)

        if key_id is not None and cred is not None and state is not None and state.sent:
            _record_key_use(session, key_id, None)

        try:
            parsed = connector.parse(dest)
            stage_rows(session, _canonical_rows(parsed.rows))
            excl, mark_seen = _series_baseline(session, connector, source.id, parsed)
            part_excl, mark_parts = _part_baseline(session, source.id, parsed)
            excl = [*excl, *part_excl]
            # Series that failed on their own: their rows are left alone, the rest diffs fully.
            complete, failed = curated.diff_scope(parsed)
            diff = compute_diff(session, source.id, complete, excl, failed)
            has_history = session.scalar(
                select(
                    select(DataPoint.id).where(DataPoint.source_id == source.id).exists()
                    | select(Run.id)
                    .where(Run.source_id == source.id, Run.id < run_id,
                           Run.status.in_(("baseline", "ok")))
                    .exists()
                )
            )
            run = session.get(Run, run_id)
            warnings = [creds.redact(w, cred) for w in parsed.warnings]
            if state is not None and state.cred is not cred:  # an exchanged token
                warnings = [creds.redact(w, state.cred) for w in warnings]
            new_release = (not force_hold and from_raw is None and has_history
                           and not key_baseline
                           and _new_vintage(session, connector, source.id, run_id, parsed.vintage))
            if new_release:
                # "; " separates the markers in run.error (_without_skip_marker).
                shown = parsed.vintage.replace("; ", ", ")
                warnings.insert(0, f"{NEW_RELEASE} {shown}: values restated, "
                                   "stored as a baseline")
            if not has_history or key_baseline or new_release:
                status = "baseline"
                if (key_baseline or new_release) and diff.existing > 0 \
                        and diff.removed / diff.existing > settings.suspect_removal_ratio:
                    # The new key returned far fewer rows (a wrong key, an outage): keep the
                    # old rows (upsert only). The flag stays for one more silent try; after a
                    # second short fetch it is cleared, so the next run's removal guard holds
                    # the removals for review instead of the source staying silent forever.
                    apply_diff(session, source.id, run_id, False, record_changes=False)
                    # First, so the 2000-character cut of run.error can't drop it.
                    warnings.insert(0, f"{SKIPPED_DELETIONS}: {diff.removed} rows "
                                       "missing (over the safety limit)")
                    if key_baseline and _skipped_deletions_before(session, source.id, run_id):
                        session.get(Source, source.id).needs_baseline = False
                    diff = replace(diff, removed=0)  # nothing was removed; the warning has N
                else:
                    apply_diff(session, source.id, run_id, complete, record_changes=False,
                               failed_datasets=failed)
                    if key_baseline:
                        # Cleared by any non-failed key baseline, even an incomplete one (it
                        # deleted nothing): a flag that waits for a complete run could keep
                        # a source silent forever.
                        session.get(Source, source.id).needs_baseline = False
            elif (
                (diff.existing > 0 and diff.removed / diff.existing > settings.suspect_removal_ratio)
                or (force_hold and diff.added + diff.altered + diff.removed > 0)
            ):
                status = "suspect_pending"
                _supersede_held(session, source.id, except_id=run_id)
                record_pending(session, source.id, run_id, complete, excl, failed)
            elif diff.added + diff.altered + diff.removed == 0:
                status = "no_change"
                if excl:  # silent baseline rows still need storing
                    apply_diff(session, source.id, run_id, complete, record_changes=False,
                               exclude_indicators=excl, failed_datasets=failed)
            else:
                apply_diff(session, source.id, run_id, complete, record_changes=True,
                           exclude_indicators=excl, failed_datasets=failed)
                status = "ok"
            if mark_seen is not None and status != "suspect_pending":
                mark_seen(release=new_release)
            if mark_parts is not None and status != "suspect_pending":
                mark_parts()
            _finish(session, run, status, diff, parsed.indicators, parsed.vintage, warnings)
        except Exception as e:  # noqa: BLE001
            run = _fail(session, run_id, e, cred, sent=state.cred if state is not None else None)
            _on_failed(session, connector, run)
            _notify(session, run, notifier, connector)
            return _detach(session, run)

        _after_run(session, connector, run)
        _notify(session, run, notifier, connector)
        return _detach(session, run)
    finally:
        session.close()
        if release is not None:
            release()


def approve_run(session_factory: SessionFactory, run_id: int, notifier: Notifier | None = None) -> Run:
    session = session_factory()
    release = None
    try:
        run = session.get(Run, run_id)
        if run is None:
            raise ValueError(f"run {run_id} not found")
        source_id = run.source_id
        session.rollback()  # end the read transaction; state is re-read under the lock
        release = _acquire_source_lock(session, source_id)  # SourceBusyError if busy
        run = session.get(Run, run_id)
        session.refresh(run)
        latest = session.scalar(
            select(func.max(Run.id)).where(
                Run.source_id == run.source_id, Run.status.in_(HELD_STATUSES)
            )
        )
        if run.status not in HELD_STATUSES or latest != run.id:
            raise ValueError(f"run {run_id} is not the latest held (suspect_pending/approve_queued) run")
        if not run.raw_path:
            raise ValueError(f"run {run_id} has no raw file")
        source = session.get(Source, run.source_id)
        connector = resolve_connector(session, source.slug)
        try:
            parsed = connector.parse(Path(run.raw_path))
            stage_rows(session, _canonical_rows(parsed.rows))
            excl, mark_seen = _series_baseline(session, connector, source.id, parsed)
            part_excl, mark_parts = _part_baseline(session, source.id, parsed)
            excl = [*excl, *part_excl]
            complete, failed = curated.diff_scope(parsed)
            diff = compute_diff(session, source.id, complete, excl, failed)
            apply_diff(session, source.id, run.id, complete, record_changes=True,
                       exclude_indicators=excl, failed_datasets=failed)
            if mark_seen is not None:
                mark_seen()
            if mark_parts is not None:
                mark_parts()
            run.trigger = "approve"
            run.error = None
            # The raw file is the single source of truth: changes were just recorded from it.
            session.execute(delete(PendingChange).where(PendingChange.run_id == run.id))
            _finish(session, run, "ok", diff, parsed.indicators, parsed.vintage, parsed.warnings)
        except Exception:
            session.rollback()
            raise
        _after_run(session, connector, run)  # e.g. watch targets are baselined once applied
        _notify(session, run, notifier)
        return _detach(session, run)
    finally:
        session.close()
        if release is not None:
            release()


def reject_run(session_factory: SessionFactory, run_id: int) -> Run:
    session = session_factory()
    release = None
    try:
        run = session.get(Run, run_id)
        if run is None:
            raise ValueError(f"run {run_id} not found")
        source_id = run.source_id
        session.rollback()
        release = _acquire_source_lock(session, source_id)  # SourceBusyError if busy
        run = session.get(Run, run_id)
        session.refresh(run)
        if run.status != "suspect_pending":
            raise ValueError(f"run {run_id} is not suspect_pending")
        run.status = "rejected"
        run.finished_at = _now()
        session.execute(delete(PendingChange).where(PendingChange.run_id == run.id))
        session.commit()
        return _detach(session, run)
    finally:
        session.close()
        if release is not None:
            release()
