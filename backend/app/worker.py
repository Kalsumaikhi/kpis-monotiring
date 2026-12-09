"""Scheduler worker: cron jobs per source, queued-run poller, job reloader, interactive
sign-in attempts (app.login_attempts) and Claude assistant batches (app.assist.batches)."""

from __future__ import annotations

import logging
import signal
import threading
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select, update

from app import login_attempts
from app.assist import batches as assist_batches
from app.connectors.registry import resolve_connector, sync_sources
from app.core.pipeline import (
    Notifier, RunNotQueuedError, SessionFactory, SourceBusyError, _acquire_source_lock,
    _safe_error, approve_run, run_source,
)
from app.models import Run, Source

log = logging.getLogger(__name__)

POLL_SECONDS = 15
RELOAD_SECONDS = 60
ASSIST_POLL_SECONDS = 5
STALE_ERROR = "worker restarted while running"


def _job_id(slug: str) -> str:
    return f"source:{slug}"


def _scheduled_run(session_factory: SessionFactory, slug: str, notifier: Notifier | None) -> None:
    try:
        run_source(session_factory, slug, trigger="schedule", notifier=notifier)
    except SourceBusyError:
        log.warning("skipped: source busy (%s)", slug)
    except Exception:  # noqa: BLE001 - keep the scheduler thread alive
        log.exception("scheduled run of %s crashed", slug)


def reload_jobs(scheduler: BackgroundScheduler, session_factory: SessionFactory,
                notifier: Notifier | None = None) -> None:
    """Make source:* jobs match the DB: add, remove, reschedule when cron changed."""
    session = session_factory()
    try:
        sources = session.scalars(select(Source).where(Source.enabled.is_(True))).all()
        wanted: dict[str, str] = {}
        for s in sources:
            try:
                resolve_connector(session, s.slug)
            except KeyError:
                log.warning("source %s has no registered connector; skipping", s.slug)
                continue
            wanted[s.slug] = s.cron
    finally:
        session.close()

    existing = {j.id: j for j in scheduler.get_jobs() if j.id.startswith("source:")}
    for job_id in set(existing) - {_job_id(slug) for slug in wanted}:
        scheduler.remove_job(job_id)
    for slug, cron in wanted.items():
        try:
            trigger = CronTrigger.from_crontab(cron, timezone="UTC")
        except ValueError:
            log.warning("source %s has invalid cron %r; skipping", slug, cron)
            continue
        job = existing.get(_job_id(slug))
        if job is None:
            scheduler.add_job(
                _scheduled_run, trigger, args=[session_factory, slug, notifier],
                id=_job_id(slug), max_instances=1, coalesce=True, misfire_grace_time=3600,
                replace_existing=True,
            )
        elif str(job.trigger) != str(trigger):
            scheduler.reschedule_job(job.id, trigger=trigger)


def poll_queued_once(session_factory: SessionFactory, notifier: Notifier | None) -> int:
    """Execute queued runs and apply approve_queued ones (oldest first); returns how many ran."""
    session = session_factory()
    try:
        queued = session.execute(
            select(Run.id, Run.trigger, Source.slug, Run.status, Run.raw_path)
            .join(Source, Source.id == Run.source_id)
            .where(Run.status.in_(("queued", "approve_queued")))
            .order_by(Run.id)
        ).all()
    finally:
        session.close()
    started = 0
    for run_id, trigger, slug, status, raw_path in queued:
        if status == "approve_queued":
            if _approve_queued(session_factory, run_id, slug, notifier):
                started += 1
            continue
        try:
            upload = trigger == "upload"  # user-supplied file: copy it, then hold for review
            run_source(session_factory, slug, trigger=trigger, notifier=notifier, run_id=run_id,
                       from_raw=raw_path if upload else None, force_hold=upload)
            started += 1
        except SourceBusyError:
            log.info("source %s busy; run %s stays queued", slug, run_id)
        except RunNotQueuedError:
            log.info("run %s already claimed; skipping", run_id)
        except Exception as e:  # noqa: BLE001
            log.exception("queued run %s (%s) crashed", run_id, slug)
            try:
                _mark_failed(session_factory, run_id, _safe_error(e))
            except Exception:  # noqa: BLE001
                log.exception("could not mark run %s failed", run_id)
    return started


def _approve_queued(session_factory: SessionFactory, run_id: int, slug: str,
                    notifier: Notifier | None) -> bool:
    try:
        approve_run(session_factory, run_id, notifier)
        return True
    except SourceBusyError:
        log.info("source %s busy; run %s stays approve_queued", slug, run_id)
    except Exception as e:  # noqa: BLE001
        log.exception("approve of run %s (%s) failed", run_id, slug)
        try:
            session = session_factory()
            try:
                session.execute(
                    update(Run).where(Run.id == run_id, Run.status == "approve_queued")
                    .values(status="suspect_pending", error=_safe_error(e))
                )
                session.commit()
            finally:
                session.close()
        except Exception:  # noqa: BLE001
            log.exception("could not return run %s to suspect_pending", run_id)
    return False


def _mark_failed(session_factory: SessionFactory, run_id: int, error: str) -> None:
    session = session_factory()
    try:
        session.execute(
            update(Run).where(Run.id == run_id, Run.status.in_(("queued", "running")))
            .values(status="failed", error=error, finished_at=datetime.now(timezone.utc))
        )
        session.commit()
    finally:
        session.close()


def sweep_stale_runs(session_factory: SessionFactory) -> int:
    """Mark orphaned `running` runs failed, unless a live process holds the source lock."""
    session = session_factory()
    try:
        rows = session.execute(
            select(Run.id, Run.source_id).where(Run.status == "running").order_by(Run.id)
        ).all()
        session.rollback()
        swept = 0
        for run_id, source_id in rows:
            try:
                release = _acquire_source_lock(session, source_id)
            except SourceBusyError:
                log.info("run %s not swept: source %s is being run elsewhere", run_id, source_id)
                continue
            try:
                res = session.execute(
                    update(Run).where(Run.id == run_id, Run.status == "running")
                    .values(status="failed", error=STALE_ERROR,
                            finished_at=datetime.now(timezone.utc))
                )
                session.commit()
                swept += res.rowcount
            finally:
                release()
        return swept
    finally:
        session.close()


def build_scheduler(session_factory: SessionFactory, notifier: Notifier | None,
                    attempts: login_attempts.AttemptWorker | None = None,
                    assist: assist_batches.AssistWorker | None = None) -> BackgroundScheduler:
    scheduler = BackgroundScheduler(
        timezone="UTC",
        job_defaults={"misfire_grace_time": 3600, "coalesce": True, "max_instances": 1},
    )
    reload_jobs(scheduler, session_factory, notifier)
    attempts = attempts or login_attempts.AttemptWorker(session_factory)
    # Its own short interval: someone is waiting in the dashboard. Each attempt runs in its
    # own thread (at most 2), so this job returns at once.
    scheduler.add_job(
        attempts.poll, "interval", seconds=login_attempts.POLL_SECONDS,
        id="poll-sign-ins", max_instances=1, coalesce=True, misfire_grace_time=30,
    )
    scheduler.add_job(
        poll_queued_once, "interval", seconds=POLL_SECONDS, args=[session_factory, notifier],
        id="poll-queued", max_instances=1, coalesce=True,
    )
    # One batch at a time, in the assist worker's own thread: the job returns at once.
    assist = assist or assist_batches.AssistWorker(session_factory)
    scheduler.add_job(
        assist.poll, "interval", seconds=ASSIST_POLL_SECONDS,
        id="poll-assist", max_instances=1, coalesce=True, misfire_grace_time=30,
    )
    scheduler.add_job(
        assist_batches.purge_old, "interval", days=1, args=[session_factory],
        id="purge-assist", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        reload_jobs, "interval", seconds=RELOAD_SECONDS, args=[scheduler, session_factory, notifier],
        id="reload-jobs", max_instances=1, coalesce=True,
    )
    return scheduler


def main() -> None:
    from app.db import SessionLocal
    from app.notify.mattermost import notifier_from_settings

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore"):  # their INFO lines print request URLs (webhook secret)
        logging.getLogger(noisy).setLevel(logging.WARNING)
    with SessionLocal() as session:
        sync_sources(session)
    swept = sweep_stale_runs(SessionLocal)
    if swept:
        log.warning("marked %d stale running run(s) as failed", swept)
    swept = login_attempts.sweep_stale_attempts(SessionLocal)
    if swept:
        log.warning("marked %d stale sign-in attempt(s) as failed", swept)
    assist_batches.reset_stale(SessionLocal)  # rows and batches left running by a restart
    assist_batches.purge_old(SessionLocal)
    assist = assist_batches.AssistWorker(SessionLocal)
    scheduler = build_scheduler(SessionLocal, notifier_from_settings(), assist=assist)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    scheduler.start()
    log.info("worker started with %d source job(s)",
             len([j for j in scheduler.get_jobs() if j.id.startswith("source:")]))
    while not stop.wait(1):
        pass
    log.info("shutting down")
    # A running batch finishes the rows in flight, starts no new one and stays queued.
    assist.stop_event.set()
    scheduler.shutdown(wait=True)
    assist.stop()


if __name__ == "__main__":
    main()
