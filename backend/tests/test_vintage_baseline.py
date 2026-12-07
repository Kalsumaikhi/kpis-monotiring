"""baseline_on_new_vintage (base.py): a new release restates values, stored as a baseline."""

import pytest
from sqlalchemy import func, select

from app.connectors import registry
from app.core import pipeline
from app.core.canonical import RawRow
from app.models import Change, DataPoint, Source
from app.notify.mattermost import format_run_message
from tests.conftest import FakeConnector


class ReleaseConnector(FakeConnector):
    baseline_on_new_vintage = True

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.vintage = "v1"

    def parse(self, raw):
        result = super().parse(raw)
        result.vintage = self.vintage
        return result


class PlainConnector(ReleaseConnector):
    baseline_on_new_vintage = False


def raw(country, value):
    return RawRow("d", "i", country, "2020", value)


class Notifier:
    def __init__(self):
        self.runs = []

    def notify_run(self, run, source, top_indicators, streak, extras=None):
        self.runs.append((run, source))


def _env(db_session, session_factory, monkeypatch, cls):
    src = Source(slug="fake", name="Fake", area="test", access="api")
    db_session.add(src)
    db_session.flush()
    conn = cls()
    monkeypatch.setitem(registry.CONNECTORS, "fake", conn)
    return src, conn, session_factory


def _changes(db_session):
    return db_session.scalar(select(func.count()).select_from(Change))


def _value(db_session, src, country):
    return db_session.scalar(select(DataPoint.value_num).where(
        DataPoint.source_id == src.id, DataPoint.country == country))


def test_new_vintage_is_a_baseline_with_a_warning(db_session, session_factory, monkeypatch):
    src, conn, sf = _env(db_session, session_factory, monkeypatch, ReleaseConnector)
    conn.rows = [raw("AT", 1), raw("BE", 2)]
    assert pipeline.run_source(sf, "fake").status == "baseline"
    conn.rows = [raw("AT", 5), raw("BE", 2), raw("CZ", 3)]
    conn.vintage = "v2"
    n = Notifier()
    run = pipeline.run_source(sf, "fake", notifier=n)
    assert run.status == "baseline"
    assert _changes(db_session) == 0
    assert _value(db_session, src, "AT") == 5 and _value(db_session, src, "CZ") == 3
    assert run.vintage == "v2"
    assert "new release v2: values restated, stored as a baseline" in run.error
    run_, source = n.runs[0]
    text = format_run_message(run_, source, [], 0, dashboard_base_url="http://d",
                              consecutive_failure_alert=3)
    assert text == ("**Fake** — baseline loaded: 3 rows\n\n"
                    ":information_source: **Fake** — new release v2: values restated, "
                    "stored as a baseline")


def test_same_vintage_diffs_normally(db_session, session_factory, monkeypatch):
    src, conn, sf = _env(db_session, session_factory, monkeypatch, ReleaseConnector)
    conn.rows = [raw("AT", 1)]
    pipeline.run_source(sf, "fake")
    conn.rows = [raw("AT", 5)]
    run = pipeline.run_source(sf, "fake")
    assert run.status == "ok" and run.altered == 1 and _changes(db_session) == 1
    assert run.error is None


def test_without_the_flag_a_new_vintage_still_diffs(db_session, session_factory, monkeypatch):
    src, conn, sf = _env(db_session, session_factory, monkeypatch, PlainConnector)
    conn.rows = [raw("AT", 1)]
    pipeline.run_source(sf, "fake")
    conn.rows = [raw("AT", 5)]
    conn.vintage = "v2"
    run = pipeline.run_source(sf, "fake")
    assert run.status == "ok" and run.altered == 1


def test_compares_with_the_last_applied_run_only(db_session, session_factory, monkeypatch):
    src, conn, sf = _env(db_session, session_factory, monkeypatch, ReleaseConnector)
    conn.rows = [raw("AT", 1)]
    pipeline.run_source(sf, "fake")
    conn.fail_download = True
    assert pipeline.run_source(sf, "fake").status == "failed"  # no vintage: ignored
    conn.fail_download = False
    conn.rows = [raw("AT", 5)]
    run = pipeline.run_source(sf, "fake")
    assert run.status == "ok"  # still v1 against the last applied v1


def test_new_vintage_keeps_the_removal_guard(db_session, session_factory, monkeypatch):
    src, conn, sf = _env(db_session, session_factory, monkeypatch, ReleaseConnector)
    conn.rows = [raw(c, 1) for c in ("AT", "BE", "CZ", "DE", "EE")]
    pipeline.run_source(sf, "fake")
    conn.rows = [raw("AT", 2)]
    conn.vintage = "v2"
    run = pipeline.run_source(sf, "fake")
    assert run.status == "baseline" and run.removed == 0
    assert db_session.scalar(select(func.count()).select_from(DataPoint)
                             .where(DataPoint.source_id == src.id)) == 5
    assert "skipped deletions" in run.error and "new release v2" in run.error
    db_session.refresh(src)
    assert src.needs_baseline is False  # per run only: the flag is not touched


@pytest.mark.parametrize("slug", ["uis"])
def test_uis_sets_the_flags(slug):
    c = registry.CONNECTORS[slug]
    assert c.baseline_on_new_vintage is True and c.attribution_needs_vintage is True
