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
import threading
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

from app import credentials as creds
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
    if left is not None and round(left - est, 6) < 0:
        session.rollback()
        raise HTTPException(402, CAP)
    b.estimate_usd = Decimal(str(est))
    b.budget_usd = Decimal(str(round(BUDGET_FACTOR * est, 6)))
    b.status, b.error = "queued", None
    _commit_active(session)
    session.refresh(b)
    return b


# --- the worker loop ----------------------------------------------------------------

SHUTDOWN = "shutdown"  # _drain's result when the worker is stopping: the batch stays queued
LEFTOVER = "Not checked (batch ended)"
RESTARTED = "worker restarted"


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


def _has_queued(session_factory, batch_id: int) -> bool:
    with session_factory() as s:
        found = s.scalar(select(AssistRow.id).where(AssistRow.batch_id == batch_id,
                                                    AssistRow.status == "queued").limit(1))
        s.commit()
        return found is not None


def _limits(session_factory, batch_id: int, in_flight: int = 0) -> tuple | None:
    """The stop to apply before the next row starts, or None to go on. Rows still running
    count at one row's estimate each, so 2 parallel rows cannot overshoot the budget or the
    monthly cap by a row."""
    with session_factory() as s:
        if aclient.key_problem(s) is not None:
            s.commit()
            return STOP_KEY_MISSING
        cost, budget = s.execute(select(AssistBatch.cost_usd, AssistBatch.budget_usd)
                                 .where(AssistBatch.id == batch_id)).one()
        reserved = in_flight * row_estimate(s) if in_flight else 0.0
        left = aclient.cap_left(s)
        s.commit()
        # rounded to the ledger's 6 decimals: 1.00 - 0.85 - 0.15 is 2.8e-17 in floats
        if budget is not None and round(float(cost) + reserved - float(budget), 6) >= 0:
            return STOP_BUDGET
        if left is not None and round(left - reserved, 6) <= 0:
            return STOP_CAP
        return None


def _finish_row(session_factory, row_id: int, cost: float) -> None:
    with session_factory() as s:
        s.execute(update(AssistRow).where(AssistRow.id == row_id).values(
            cost_usd=AssistRow.cost_usd + Decimal(str(round(cost, 6)))))
        s.commit()


def _run_row(session_factory, row_id: int, client, cache: dict, http: httpx.Client) -> float:
    cost = 0.0
    try:
        cost = matcher.match_row(session_factory, row_id, client, cache, http)
        return cost
    except matcher.KeyRejected as e:
        cost = getattr(e, "cost", 0.0)  # what the row spent before the 401
        raise
    finally:
        _finish_row(session_factory, row_id, cost)


def _drain(session_factory, batch_id: int, client, cache: dict, http,
           stop_event: threading.Event | None = None) -> tuple | str | None:
    """Run the batch's queued rows until none is left or a stop applies; returns the stop,
    or SHUTDOWN when stop_event was set (rows in flight finish, no new row starts)."""
    stop: tuple | str | None = None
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
            if stop_event is not None and stop_event.is_set():
                stop = SHUTDOWN
                break
            # the limits apply only when a row is waiting: a batch whose rows are all
            # checked ends done, even when the last one took it past the budget
            row_id = None
            if _has_queued(session_factory, batch_id):
                stop = _limits(session_factory, batch_id, len(pending))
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
    if stop == SHUTDOWN or (stop_event is not None and stop_event.is_set() and stop is None):
        return SHUTDOWN
    return stop


def _finalise(session_factory, batch_id: int, stop: tuple | str | None) -> bool:
    """End the batch; False (nothing changed) when rows were re-queued meanwhile and no stop
    applies, so the loop runs them. The batch row is locked against a concurrent retry.

    SHUTDOWN puts the batch back to queued with its queued rows, to resume after a restart.
    Otherwise no row is left queued or checking in an ended batch."""
    with session_factory() as s:
        b = s.get(AssistBatch, batch_id, with_for_update=True)
        if b is None:
            return True
        leftover = (AssistRow.batch_id == batch_id)
        if stop == SHUTDOWN:
            s.execute(update(AssistRow).where(leftover, AssistRow.status == "checking")
                      .values(status="queued"))
            b.status = "queued"
            s.commit()
            return True
        if stop is None:
            if s.scalar(select(AssistRow.id).where(leftover, AssistRow.status == "queued")
                        .limit(1)):
                s.rollback()
                return False
            b.status, b.error = "done", None
        else:
            b.status, b.error, row_status, row_error = stop
            s.execute(update(AssistRow).where(leftover, AssistRow.status == "queued")
                      .values(status=row_status, error=row_error))
        s.execute(update(AssistRow)
                  .where(leftover, AssistRow.status.in_(("queued", "checking")))
                  .values(status="error", error=LEFTOVER))
        b.finished_at = _now()
        s.commit()
        return True


def _mark_key_used(session_factory, cred_id: int) -> None:
    """Once per batch run in which Claude answered: the Claude key's last_used_at is now and
    its last_error is cleared. Not after a rejected key (that row set last_error)."""
    try:
        with session_factory() as s:
            creds.mark_used(s, cred_id, None)
    except Exception as e:  # noqa: BLE001 - bookkeeping only
        log.warning("assist batch: could not mark the Claude key used: %s", type(e).__name__)


def run_batch(session_factory, batch_id: int, stop_event: threading.Event | None = None) -> None:
    """Run one claimed (`running`) batch to its end, or until stop_event is set (then it
    stays queued). Never raises."""
    try:
        with session_factory() as s:
            cred_id = aclient.claude_key_id(s)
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
                stop = _drain(session_factory, batch_id, client, cache, http, stop_event)
                if _finalise(session_factory, batch_id, stop):
                    break
        if cache.get(matcher.ANSWERED) and stop != STOP_KEY_REJECTED and cred_id is not None:
            _mark_key_used(session_factory, cred_id)
    except Exception as e:  # noqa: BLE001 - keep the worker alive; the batch says why
        log.exception("assist batch %s crashed", batch_id)
        try:
            _finalise(session_factory, batch_id,
                      ("failed", f"unexpected error: {type(e).__name__}", "error",
                       "Not checked (batch failed)"))
        except Exception:  # noqa: BLE001
            log.exception("could not mark assist batch %s failed", batch_id)


def poll_assist_once(session_factory, stop_event: threading.Event | None = None) -> int:
    """Claim the oldest queued batch and run it; returns 1 when one ran, else 0."""
    if stop_event is not None and stop_event.is_set():
        return 0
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
    run_batch(session_factory, bid, stop_event)
    return 1


class AssistWorker:
    """Runs assist batches in one dedicated thread. The scheduler calls poll() every few
    seconds; it returns at once (no "maximum number of running instances" log while a batch
    runs). stop() makes the running batch finish its rows in flight, start no new row and
    go back to queued, so it resumes after the restart."""

    def __init__(self, session_factory) -> None:
        self.sf = session_factory
        self.stop_event = threading.Event()
        self._mu = threading.Lock()
        self._thread: threading.Thread | None = None

    def poll(self) -> bool:
        with self._mu:
            if self.stop_event.is_set() or (self._thread is not None and self._thread.is_alive()):
                return False
            self._thread = threading.Thread(target=self._run, name="assist-batch", daemon=True)
            self._thread.start()
            return True

    def _run(self) -> None:
        try:
            poll_assist_once(self.sf, self.stop_event)
        except Exception as e:  # noqa: BLE001 - keep the worker alive
            log.error("assist poll crashed: %s", type(e).__name__)

    def stop(self, timeout: float | None = None) -> None:
        self.stop_event.set()
        with self._mu:
            t = self._thread
        if t is not None:
            t.join(timeout)


def reset_stale(session_factory) -> tuple[int, int]:
    """At worker start: batches left `running` go back to `queued` with their `checking`
    rows; a `checking` row in any other batch ends `error` ("worker restarted"). Returns
    (rows re-queued, batches re-queued)."""
    with session_factory() as s:
        running = select(AssistBatch.id).where(AssistBatch.status == "running")
        rows = s.execute(update(AssistRow).where(AssistRow.status == "checking",
                                                 AssistRow.batch_id.in_(running))
                         .values(status="queued")).rowcount
        s.execute(update(AssistRow).where(AssistRow.status == "checking")
                  .values(status="error", error=RESTARTED))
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
    """Put a row back in the queue and give the batch room for it: under the batch lock the
    budget grows by BUDGET_FACTOR x one row's estimate for every retried row (a finished
    batch from max(budget, spend)). A finished batch is queued again, which needs the
    assistant ready and no other active batch (422 / 409). The monthly cap must cover one
    row's estimate for every row the batch still has queued (402)."""
    row = _row_or_404(session, row_id)
    if row.added_at is not None:
        raise HTTPException(409, "already added")
    if row.status in ("queued", "checking"):
        raise HTTPException(409, "this row is already queued or being checked")
    b = session.get(AssistBatch, row.batch_id, with_for_update=True)  # vs _finalise, retries
    session.refresh(b)
    row = session.get(AssistRow, row_id, with_for_update=True, populate_existing=True)
    if row.added_at is not None or row.status in ("queued", "checking"):
        session.rollback()
        raise HTTPException(409, "this row changed meanwhile; reload and try again")
    finished = b.status in FINAL_BATCH
    if finished:
        if (err := _not_ready(session)) is not None:
            session.rollback()
            raise err
        if _active_batch(session) is not None:
            session.rollback()
            raise HTTPException(409, ACTIVE)
    per = row_estimate(session)
    queued = session.scalar(select(func.count()).where(AssistRow.batch_id == b.id,
                                                       AssistRow.status == "queued"))
    left = aclient.cap_left(session)
    if left is not None and round(left - per * (queued + 1), 6) < 0:
        session.rollback()
        raise HTTPException(402, CAP)
    if b.status != "draft":  # a draft gets its budget at start
        floor = (max(float(b.budget_usd or 0), float(b.cost_usd or 0)) if finished
                 else float(b.budget_usd or 0))
        b.budget_usd = Decimal(str(round(floor + BUDGET_FACTOR * per, 6)))
    if finished:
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


CHANGED = "this row changed meanwhile"


def _lock_row(session: Session, row_id: int, proposal: dict) -> AssistRow:
    """Re-read the row FOR UPDATE in the add's own transaction: a retry or an edit that
    landed since the row was read makes the add refuse (409) instead of adding stale data."""
    row = session.get(AssistRow, row_id, with_for_update=True, populate_existing=True)
    if row is None or row.proposal != proposal:
        raise HTTPException(409, CHANGED)
    reason = addable_reason(row)
    if reason:
        raise HTTPException(409, reason)
    return row


def kpi_name_to_save(row: AssistRow) -> str | None:
    """The KPI name Add selected saves for a custom row (Claude's or the edited kpi_name,
    else the name the owner typed); None for other kinds (a built-in row saves a series id)."""
    p = row.proposal or {}
    if p.get("kind") != "custom":
        return None
    return (p.get("kpi_name") or "").strip() or row.kpi_name


def _add_builtin(session: Session, row: AssistRow) -> None:
    p = dict(row.proposal)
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
        _lock_row(session, row_id, p)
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
    p = dict(row.proposal)
    row = _lock_row(session, row.id, p)
    url = (p.get("url") or "").strip()
    problem = url_problem(url)
    if problem:
        raise HTTPException(422, problem)
    if not destination_allowed(urlsplit(url).hostname or ""):  # never an internal address
        raise HTTPException(422, NOT_ALLOWED)
    name = kpi_name_to_save(row)
    if not name or len(name) > 200:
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
