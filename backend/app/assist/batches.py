"""Assistant batches: estimate, start, the worker loop, retry, edit and Add selected.

A batch is created as a `draft` with its rows (all `queued`), then started: it gets an
estimate and a budget of BUDGET_FACTOR x the estimate and becomes `queued`. At most one
batch is queued or running (a partial unique index; a lost race is a 409, never a 500).

The worker (poll_assist_once) claims the oldest queued batch and runs it: rows go through
matcher.match_row, up to PARALLEL at a time, each with its own session, and all sharing one
per-batch cache and HTTP client. Before each row starts, the loop checks the Claude key, the
batch budget and the monthly cap; when one fails, the rows still queued end
`skipped_budget` ("Not checked (budget)") or `error` ("Claude key missing"/"rejected"), and
the batch ends `stopped` or `failed`. Otherwise it ends `done`.

Nothing is added by the loop. Add selected (add_rows) is the owner's explicit approval; it
re-checks each row's addability and, for links, the destination policy, then appends the
series under the source lock or creates the custom KPI, one transaction per row.
"""

from __future__ import annotations

import logging
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.routes_sources import SERIES_CHANGE
from app.api.routes_watch import create_custom_kpi
from app.api.util import source_lock
from app.assist import client as aclient
from app.assist import matcher
from app.connectors import curated
from app.connectors.registry import CONNECTORS
from app.connectors.watch.fetch import NOT_ALLOWED, destination_allowed
from app.connectors.watch.testing import url_problem
from app.core.pipeline import _supersede_held
from app.models import ASSIST_ACTIVE_BATCH_STATUSES, AssistBatch, AssistRow, Source

log = logging.getLogger(__name__)

PARALLEL = 2
ROW_ESTIMATE_USD = 0.15  # per row until MIN_HISTORY rows with a recorded cost exist
MIN_HISTORY = 10
HISTORY_ROWS = 200
BUDGET_FACTOR = 2
MINUTES_PER_ROW = 0.5
RETENTION = timedelta(days=90)

FINISHED_ROW = ("ready", "attention", "not_found", "covered", "error")
ADDABLE_STATUS = ("ready", "attention")
ADDABLE_KIND = ("builtin", "custom")
FINAL_BATCH = ("done", "stopped", "failed")

ACTIVE = "a batch is already running"
CAP = "monthly Claude cap reached"
BUSY = "a check is running for this source; try again when it finishes"
BUDGET_ROW = "Not checked (budget)"
KEY_MISSING = "Claude key missing"
KEY_REJECTED = "Claude key rejected"

# (batch status, batch error, status and error for the rows still queued)
STOP_BUDGET = ("stopped", "batch budget reached", "skipped_budget", BUDGET_ROW)
STOP_CAP = ("stopped", CAP, "skipped_budget", BUDGET_ROW)
STOP_KEY_MISSING = ("failed", KEY_MISSING, "error", KEY_MISSING)
STOP_KEY_REJECTED = ("failed", KEY_REJECTED, "error", KEY_REJECTED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- estimate and start -------------------------------------------------------------

def row_estimate(session: Session) -> float:
    """USD per row: ROW_ESTIMATE_USD until MIN_HISTORY checked rows have a recorded cost,
    then the mean cost of the last HISTORY_ROWS of them."""
    recent = (select(AssistRow.cost_usd)
              .where(AssistRow.status.in_(FINISHED_ROW), AssistRow.cost_usd > 0)
              .order_by(AssistRow.updated_at.desc(), AssistRow.id.desc())
              .limit(HISTORY_ROWS).subquery())
    n, total = session.execute(select(func.count(), func.coalesce(func.sum(recent.c.cost_usd), 0))
                               .select_from(recent)).one()
    if n < MIN_HISTORY:
        return ROW_ESTIMATE_USD
    return float(total) / n


def estimate(session: Session, n_rows: int) -> float:
    return round(n_rows * row_estimate(session), 6)


def minutes(n_rows: int) -> int:
    return -int(-n_rows * MINUTES_PER_ROW // 1)  # ceil


def _active_batch(session: Session) -> int | None:
    return session.scalar(select(AssistBatch.id).where(
        AssistBatch.status.in_(ASSIST_ACTIVE_BATCH_STATUSES)).limit(1))


def _not_ready(session: Session) -> HTTPException | None:
    reason = aclient.key_problem(session)
    if reason is None:
        return None
    return HTTPException(422, f"Claude assistant not ready: {aclient.NOT_READY.get(reason, reason)}")


def _commit_active(session: Session) -> None:
    """Commit a change that makes a batch active; the unique index's 409 on a lost race."""
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(409, ACTIVE) from None


def start(session: Session, batch_id: int) -> AssistBatch:
    """Queue a draft batch with its estimate and budget. 404 unknown, 409 not a draft or
    another batch active, 422 not ready or no rows, 402 monthly cap below the estimate."""
    b = session.get(AssistBatch, batch_id)
    if b is None:
        raise HTTPException(404, "batch not found")
    if b.status != "draft":
        raise HTTPException(409, "this batch has already been started")
    if (err := _not_ready(session)) is not None:
        session.commit()  # keeps the settings row if the check created it
        raise err
    n = session.scalar(select(func.count()).where(AssistRow.batch_id == batch_id))
    if not n:
        raise HTTPException(422, "this batch has no rows")
    if _active_batch(session) is not None:
        raise HTTPException(409, ACTIVE)
    est = estimate(session, n)
    left = aclient.cap_left(session)
    if left is not None and left < est:
        session.rollback()
        raise HTTPException(402, CAP)
    b.estimate_usd = Decimal(str(est))
    b.budget_usd = Decimal(str(round(BUDGET_FACTOR * est, 6)))
    b.status, b.error = "queued", None
    _commit_active(session)
    session.refresh(b)
    return b


# --- the worker loop ----------------------------------------------------------------

def _claim(session_factory, batch_id: int) -> int | None:
    """The next queued row of the batch (by position), set to checking; None when none."""
    with session_factory() as s:
        rid = s.execute(text(
            """
            UPDATE assist_rows SET status = 'checking', updated_at = now()
            WHERE id = (SELECT id FROM assist_rows WHERE batch_id = :b AND status = 'queued'
                        ORDER BY position, id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING id
            """), {"b": batch_id}).scalar()
        s.commit()
        return rid


def _limits(session_factory, batch_id: int) -> tuple | None:
    """The stop to apply before the next row starts, or None to go on."""
    with session_factory() as s:
        if aclient.key_problem(s) is not None:
            s.commit()
            return STOP_KEY_MISSING
        cost, budget = s.execute(select(AssistBatch.cost_usd, AssistBatch.budget_usd)
                                 .where(AssistBatch.id == batch_id)).one()
        if budget is not None and cost >= budget:
            return STOP_BUDGET
        left = aclient.cap_left(s)
        s.commit()
        if left is not None and left <= 0:
            return STOP_CAP
        return None


def _finish_row(session_factory, row_id: int, cost: float) -> None:
    with session_factory() as s:
        s.execute(update(AssistRow).where(AssistRow.id == row_id).values(
            cost_usd=AssistRow.cost_usd + Decimal(str(round(cost, 6)))))
        s.commit()


def _run_row(session_factory, row_id: int, client, cache: dict, http: httpx.Client) -> float:
    cost = matcher.match_row(session_factory, row_id, client, cache, http)
    _finish_row(session_factory, row_id, cost)
    return cost


def _drain(session_factory, batch_id: int, client, cache: dict, http) -> tuple | None:
    """Run the batch's queued rows until none is left or a stop applies; returns the stop."""
    stop: tuple | None = None
    pending: set[Future] = set()

    def collect(futures) -> None:
        nonlocal stop
        for f in futures:
            pending.discard(f)
            exc = f.exception()
            if isinstance(exc, matcher.KeyRejected):
                stop = STOP_KEY_REJECTED
            elif exc is not None:  # match_row never raises for a row; a bookkeeping failure
                log.warning("assist batch %s: row task failed: %s", batch_id, type(exc).__name__)

    with ThreadPoolExecutor(max_workers=PARALLEL, thread_name_prefix="assist") as pool:
        while stop is None:
            if len(pending) >= PARALLEL:
                collect(wait(pending, return_when=FIRST_COMPLETED).done)
                continue
            collect([f for f in pending if f.done()])
            if stop is not None:
                break
            stop = _limits(session_factory, batch_id)
            if stop is not None:
                break
            row_id = _claim(session_factory, batch_id)
            if row_id is None:
                if not pending:
                    break
                collect(wait(pending, return_when=FIRST_COMPLETED).done)
                continue
            pending.add(pool.submit(_run_row, session_factory, row_id, client, cache, http))
        collect(wait(pending).done if pending else [])
    return stop


def _finalise(session_factory, batch_id: int, stop: tuple | None) -> bool:
    """End the batch; False (nothing changed) when rows were re-queued meanwhile and no stop
    applies, so the loop runs them. The batch row is locked against a concurrent retry."""
    with session_factory() as s:
        b = s.get(AssistBatch, batch_id, with_for_update=True)
        if b is None:
            return True
        if stop is None:
            if s.scalar(select(AssistRow.id).where(AssistRow.batch_id == batch_id,
                                                   AssistRow.status == "queued").limit(1)):
                s.rollback()
                return False
            b.status, b.error = "done", None
        else:
            b.status, b.error, row_status, row_error = stop
            s.execute(update(AssistRow).where(AssistRow.batch_id == batch_id,
                                              AssistRow.status == "queued")
                      .values(status=row_status, error=row_error))
        b.finished_at = _now()
        s.commit()
        return True


def run_batch(session_factory, batch_id: int) -> None:
    """Run one claimed (`running`) batch to its end. Never raises."""
    try:
        with session_factory() as s:
            try:
                client = aclient.client_factory(s)
            except aclient.AssistUnavailable:
                s.rollback()
                client = None
        if client is None:
            _finalise(session_factory, batch_id, STOP_KEY_MISSING)
            return
        cache: dict = {}  # one per batch: catalogue searches, series checks, web search off
        with httpx.Client() as http:
            while True:
                stop = _drain(session_factory, batch_id, client, cache, http)
                if _finalise(session_factory, batch_id, stop):
                    return
    except Exception as e:  # noqa: BLE001 - keep the worker alive; the batch says why
        log.exception("assist batch %s crashed", batch_id)
        try:
            _finalise(session_factory, batch_id,
                      ("failed", f"unexpected error: {type(e).__name__}", "error",
                       "Not checked (batch failed)"))
        except Exception:  # noqa: BLE001
            log.exception("could not mark assist batch %s failed", batch_id)


def poll_assist_once(session_factory) -> int:
    """Claim the oldest queued batch and run it; returns 1 when one ran, else 0."""
    with session_factory() as s:
        oldest = (select(AssistBatch.id).where(AssistBatch.status == "queued")
                  .order_by(AssistBatch.created_at, AssistBatch.id).limit(1).scalar_subquery())
        bid = s.execute(update(AssistBatch)
                        .where(AssistBatch.id == oldest, AssistBatch.status == "queued")
                        .values(status="running", finished_at=None,
                                started_at=func.coalesce(AssistBatch.started_at, func.now()))
                        .returning(AssistBatch.id)).scalar()
        s.commit()
    if bid is None:
        return 0
    run_batch(session_factory, bid)
    return 1


def reset_stale(session_factory) -> tuple[int, int]:
    """At worker start: rows left `checking` and batches left `running` go back to `queued`.
    Returns (rows, batches) reset."""
    with session_factory() as s:
        rows = s.execute(update(AssistRow).where(AssistRow.status == "checking")
                         .values(status="queued")).rowcount
        batches = s.execute(update(AssistBatch).where(AssistBatch.status == "running")
                            .values(status="queued")).rowcount
        s.commit()
    if rows or batches:
        log.warning("reset %d assist row(s) and %d batch(es) left running", rows, batches)
    return rows, batches


def purge_old(session_factory) -> int:
    """Delete batches (and their rows) created more than 90 days ago; never an active one."""
    with session_factory() as s:
        n = s.execute(delete(AssistBatch).where(
            AssistBatch.created_at < _now() - RETENTION,
            AssistBatch.status.not_in(ASSIST_ACTIVE_BATCH_STATUSES))).rowcount
        s.commit()
    return n


# --- retry and edit -----------------------------------------------------------------

def _row_or_404(session: Session, row_id: int, lock: bool = False) -> AssistRow:
    row = session.get(AssistRow, row_id, with_for_update=lock)
    if row is None:
        raise HTTPException(404, "row not found")
    return row


def retry(session: Session, row_id: int) -> AssistRow:
    """Put a row back in the queue. A finished batch is queued again, with its budget raised
    to its spend plus BUDGET_FACTOR x one row's estimate; that needs the assistant ready, no
    other active batch and room under the monthly cap (422 / 409 / 402)."""
    row = _row_or_404(session, row_id)
    if row.added_at is not None:
        raise HTTPException(409, "already added")
    if row.status in ("queued", "checking"):
        raise HTTPException(409, "this row is already queued or being checked")
    b = session.get(AssistBatch, row.batch_id, with_for_update=True)  # vs _finalise
    if b.status in FINAL_BATCH:
        if (err := _not_ready(session)) is not None:
            session.rollback()
            raise err
        if _active_batch(session) is not None:
            session.rollback()
            raise HTTPException(409, ACTIVE)
        per = row_estimate(session)
        left = aclient.cap_left(session)
        if left is not None and left < per:
            session.rollback()
            raise HTTPException(402, CAP)
        floor = max(float(b.budget_usd or 0), float(b.cost_usd or 0))
        b.budget_usd = Decimal(str(round(floor + BUDGET_FACTOR * per, 6)))
        b.status, b.error, b.finished_at = "queued", None, None
    row.status, row.error = "queued", None
    _commit_active(session)
    session.refresh(row)
    return row


def patch_row(session: Session, row_id: int, proposal: dict) -> AssistRow:
    """Replace a row's proposal (the owner's edit) and re-verify it now with matcher.verify,
    exactly as after Claude's propose. 409 for a row already added or being checked."""
    row = _row_or_404(session, row_id)
    if row.added_at is not None:
        raise HTTPException(409, "already added")
    if row.status == "checking":
        raise HTTPException(409, "this row is being checked; try again when it finishes")
    session.commit()  # no transaction held during the link test
    p = matcher._clean(proposal)
    status, test = matcher.verify(session, p)
    row = _row_or_404(session, row_id, lock=True)
    if row.added_at is not None or row.status == "checking":
        session.rollback()
        raise HTTPException(409, "this row changed meanwhile; reload and try again")
    row.proposal, row.test, row.status, row.error = p, test, status, None
    row.advice, row.confidence = p["notes"] or None, p["confidence"]
    session.commit()
    session.refresh(row)
    return row


# --- Add selected -------------------------------------------------------------------

def addable_reason(row: AssistRow) -> str | None:
    """None when Add selected may add the row, else why not. `attention` rows are addable
    only when their check passed and they were downgraded (key, licence, low confidence);
    a failed test must be edited and re-tested first."""
    if row.added_at is not None:
        return "already added"
    kind = (row.proposal or {}).get("kind")
    if row.status not in ADDABLE_STATUS or kind not in ADDABLE_KIND:
        return "not addable"
    if row.status == "attention" and not (row.test or {}).get("attention"):
        return "the test failed: edit and re-test"
    return None


def _ensure_source(session: Session, c) -> Source:
    """The connector's sources row, created as sync_sources would (disabled when it needs a
    key or a licence) if the worker has not created it yet."""
    cron = getattr(c, "default_cron", None)
    values = {"slug": c.slug, "name": c.name, "area": c.area, "access": c.access,
              "enabled": not (getattr(c, "requires_key", False)
                              or getattr(c, "requires_licence", False))}
    if cron:
        values["cron"] = cron
    session.execute(insert(Source).values(**values).on_conflict_do_nothing(index_elements=["slug"]))
    return session.scalar(select(Source).where(Source.slug == c.slug))


def _add_builtin(session: Session, row: AssistRow) -> None:
    p = row.proposal
    c = CONNECTORS.get(p.get("source_slug") or "")
    if c is None or not curated.supports_series(c):
        raise HTTPException(422, "this source doesn't have a series list")
    try:
        (series_id,) = curated.validate_series([p.get("series_id")])
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    src = _ensure_source(session, c)
    sid, row_id = src.id, row.id
    session.commit()
    with source_lock(session, sid, BUSY):
        src = session.get(Source, sid)
        session.refresh(src)  # it may have changed while we waited
        current = curated.curated_series(src, c.DEFAULT_SERIES)
        if series_id not in current:  # already tracked: nothing to change
            if len(current) >= curated.MAX_SERIES:
                raise HTTPException(422, f"at most {curated.MAX_SERIES} series")
            curated.set_series(session, src, [*current, series_id], c.DEFAULT_SERIES)
            # a held run was fetched for the old list (as the series editor does)
            _supersede_held(session, sid, reason=SERIES_CHANGE)
        session.get(AssistRow, row_id).added_at = _now()
        session.commit()


def _add_custom(session: Session, row: AssistRow) -> None:
    p = row.proposal
    url = (p.get("url") or "").strip()
    problem = url_problem(url)
    if problem:
        raise HTTPException(422, problem)
    if not destination_allowed(urlsplit(url).hostname or ""):  # never an internal address
        raise HTTPException(422, NOT_ALLOWED)
    name = (p.get("kpi_name") or "").strip() or row.kpi_name
    if len(name) > 200:
        raise HTTPException(422, "KPI name must be 1-200 characters")
    kind = p.get("page_kind") if p.get("page_kind") in matcher.PAGE_KINDS else "auto"
    create_custom_kpi(session, row.source_name, name, url, kind, p.get("selector") or None)
    row.added_at = _now()
    session.commit()


def add_rows(session: Session, batch_id: int, row_ids: list[int]) -> dict:
    """Add the chosen rows: {"added": [ids], "skipped": [{"id", "reason"}]}. Each row is its
    own transaction; a refusal (409 busy or a name clash, 422) goes into skipped with its
    reason and leaves the row as it was."""
    if session.get(AssistBatch, batch_id) is None:
        raise HTTPException(404, "batch not found")
    added: list[int] = []
    skipped: list[dict] = []
    for rid in dict.fromkeys(row_ids):
        row = session.get(AssistRow, rid)
        if row is None or row.batch_id != batch_id:
            skipped.append({"id": rid, "reason": "not in this batch"})
            continue
        reason = addable_reason(row)
        if reason:
            skipped.append({"id": rid, "reason": reason})
            continue
        try:
            if row.proposal["kind"] == "builtin":
                _add_builtin(session, row)
            else:
                _add_custom(session, row)
            added.append(rid)
        except HTTPException as e:
            session.rollback()
            skipped.append({"id": rid, "reason": str(e.detail)})
        except Exception as e:  # noqa: BLE001 - one row's failure never stops the others
            session.rollback()
            log.warning("assist add of row %s failed: %s", rid, type(e).__name__)
            skipped.append({"id": rid, "reason": f"unexpected error: {type(e).__name__}"})
    return {"added": added, "skipped": skipped}
