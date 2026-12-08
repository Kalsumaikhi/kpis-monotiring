"""Curated series lists (Plan 3b Task 1) and the shared keyed-source rules."""

import json

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text

from app import credentials as creds
from app.api import deps
from app.api.main import create_app
from app.config import get_settings
from app.connectors import curated, registry
from app.connectors.base import IndicatorMeta, ParseResult
from app.core import pipeline
from app.core.canonical import RawRow
from app.models import Change, Credential, DataPoint, PendingChange, Run, Source
from tests.conftest import FakeConnector, api_client

AUTH = ("anyone", "secret")


class CuratedFake:
    """A portal-style connector: one dataset per series, indicator codes namespaced by it."""

    slug = "cur"
    name = "Curated"
    area = "economic"
    access = "api"
    raw_suffix = ".json"
    DEFAULT_SERIES = ("A", "B")

    def __init__(self):
        self.values: dict[str, float] = {}
        self.missing: set[str] = set()  # series the portal answers 404 for
        self.silent: set[str] = set()  # series that come back empty, with no error recorded
        self.requested: list[list[str]] = []

    def download(self, client, dest, series):
        self.requested.append(list(series))
        data = {s: self.values.get(s, 1.0) for s in series
                if s not in self.missing and s not in self.silent}
        failed = {s: "HTTP 404" for s in series if s in self.missing}
        dest.write_text(json.dumps({"series": list(series), "data": data, "failed": failed}))

    def parse(self, raw):
        doc = json.loads(raw.read_text())
        rows = [RawRow(dataset=s, indicator=f"{s}.v", country="AT", period="2025", value=v)
                for s, v in doc["data"].items()]
        result = ParseResult(rows=rows, complete=True,
                             indicators=[IndicatorMeta(code=f"{s}.v", name=s) for s in doc["series"]])
        return curated.apply_series_failures(result, doc["failed"], doc["series"])


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())


@pytest.fixture
def cur(db_session, session_factory, monkeypatch):
    src = Source(slug="cur", name="Curated", area="economic", access="api")
    db_session.add(src)
    db_session.flush()
    conn = CuratedFake()
    monkeypatch.setitem(registry.CONNECTORS, "cur", conn)
    return src, conn, session_factory


@pytest.fixture
def client(db_session, session_factory, monkeypatch):
    monkeypatch.setattr(get_settings(), "dashboard_password", "secret")
    app = create_app()
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.get_session_factory] = lambda: session_factory
    c = api_client(app)
    c.auth = AUTH
    return c


def _points(db_session, sid):
    return dict(db_session.execute(
        select(DataPoint.dataset, DataPoint.value_num).where(DataPoint.source_id == sid)).all())


def _changes(db_session, sid):
    return db_session.scalar(select(func.count()).select_from(Change).where(Change.source_id == sid))


# --- curated_series -------------------------------------------------------------------------

def test_curated_series_defaults_and_config():
    assert curated.curated_series({}, ("A", "B")) == ["A", "B"]
    assert curated.curated_series(None, ["A"]) == ["A"]
    assert curated.curated_series({"series": ["X", "Y"]}, ("A",)) == ["X", "Y"]
    assert curated.curated_series({"series": None}, ("A",)) == ["A"]
    src = Source(slug="x", name="x", area="a", access="api", config={"series": ["Z"]})
    assert curated.curated_series(src, ("A",)) == ["Z"]


def test_supports_series():
    assert curated.supports_series(CuratedFake())
    assert not curated.supports_series(FakeConnector())


def test_validate_series_rejects_long_input_before_checking_ids():
    with pytest.raises(ValueError, match="at most 500"):
        curated.validate_series([""] + ["a"] * 600)


@pytest.mark.parametrize("ids, msg", [
    ([], "at least one"),
    ([""], "1-200"),
    (["x" * 201], "1-200"),
    (["café"], "printable ASCII"),
    (["a\tb"], "printable ASCII"),
    ([" a"], "spaces"),
    ([f"s{i}" for i in range(501)], "at most 500"),
    ([1], "text"),
])
def test_validate_series_rejects(ids, msg):
    with pytest.raises(ValueError, match=msg):
        curated.validate_series(ids)


def test_validate_series_dedupes_in_order():
    assert curated.validate_series(["B", "A", "B", "x" * 200]) == ["B", "A", "x" * 200]


# --- per-series failures ---------------------------------------------------------------------

def test_apply_series_failures_marks_incomplete_with_one_warning():
    r = ParseResult(rows=[], complete=True, indicators=[], warnings=["other"])
    out = curated.apply_series_failures(r, {"B": "HTTP 404", "C": "unknown id"}, ["A", "B", "C"])
    assert out is r and r.complete is False
    assert r.warnings[0] == "incomplete: 2 of 3 series failed: B (HTTP 404), C (unknown id)"
    assert r.warnings[1] == "other"


def test_apply_series_failures_no_failures_is_noop():
    r = ParseResult(rows=[], complete=True, indicators=[])
    assert curated.apply_series_failures(r, {}, ["A"]) is r
    assert r.complete is True and r.warnings == []


def test_apply_series_failures_all_failed_raises_and_reason_is_safe():
    r = ParseResult(rows=[], complete=True, indicators=[])
    with pytest.raises(curated.AllSeriesFailed, match="all 1 series failed: A"):
        curated.apply_series_failures(r, {"A": "boom https://x.example/?api_key=s3cret"}, ["A"])
    r = ParseResult(rows=[], complete=True, indicators=[])
    curated.apply_series_failures(r, {"A": "see https://x.example/?api_key=s3cret " + "z" * 300},
                                  ["A", "B"])
    assert "s3cret" not in r.warnings[0] and len(r.warnings[0]) < 200


# --- pipeline -------------------------------------------------------------------------------

def test_download_gets_configured_series(cur, db_session):
    src, conn, sf = cur
    assert pipeline.run_source(sf, "cur").status == "baseline"
    src.config = {"series": ["B", "C"]}
    db_session.flush()
    pipeline.run_source(sf, "cur")
    assert conn.requested == [["A", "B"], ["B", "C"]]


def test_added_series_first_fetch_is_silent(cur, db_session, client):
    src, conn, sf = cur
    assert pipeline.run_source(sf, "cur").status == "baseline"
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A", "B"]
    r = client.patch("/api/sources/cur", json={"series": ["A", "B", "C"]})
    assert r.status_code == 200, r.text
    assert r.json()["series"] == ["A", "B", "C"]
    conn.values = {"A": 2.0, "C": 5.0}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "ok" and (run.added, run.altered, run.removed) == (0, 1, 0)
    assert _points(db_session, src.id)["C"] == 5
    assert db_session.scalar(select(func.count()).select_from(Change).where(
        Change.source_id == src.id, Change.dataset == "C")) == 0
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A", "B", "C"]
    conn.values = {"A": 2.0, "C": 6.0}  # after its baseline, C alerts as usual
    run = pipeline.run_source(sf, "cur")
    assert run.status == "ok" and run.altered == 1


def test_added_series_alone_is_no_change_but_stored(cur, db_session, client):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    client.patch("/api/sources/cur", json={"series": ["A", "B", "C"]})
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change"
    assert set(_points(db_session, src.id)) == {"A", "B", "C"}


def test_failed_new_series_stays_unseen(cur, db_session, client):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    client.patch("/api/sources/cur", json={"series": ["A", "B", "NOPE"]})
    conn.missing = {"NOPE"}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change"
    assert run.error.startswith("incomplete: 1 of 3 series failed: NOPE (HTTP 404)")
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A", "B"]
    # The id works later: its first rows are still a silent baseline.
    conn.missing = set()
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change" and _changes(db_session, src.id) == 0


def test_series_failure_is_incomplete_not_removal(cur, db_session):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    conn.missing = {"B"}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change" and run.removed == 0
    assert "B" in _points(db_session, src.id)
    conn.missing = {"A", "B"}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "failed" and "all 2 series failed" in run.error


def test_removed_series_data_deleted_silently(cur, db_session, client):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    r = client.patch("/api/sources/cur", json={"series": ["A"]})
    assert r.status_code == 200
    db_session.expire_all()
    assert set(_points(db_session, src.id)) == {"A"}
    assert db_session.get(Source, src.id).config["series_seen"] == ["A"]
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change" and run.removed == 0
    assert _changes(db_session, src.id) == 0
    # Re-adding it later is a fresh silent baseline.
    client.patch("/api/sources/cur", json={"series": ["A", "B"]})
    conn.values = {"B": 7.0}
    assert pipeline.run_source(sf, "cur").status == "no_change"
    assert _points(db_session, src.id)["B"] == 7


def test_series_change_supersedes_held_run(cur, db_session, client):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    conn.values = {"B": 9.0}
    held = pipeline.run_source(sf, "cur", force_hold=True)
    assert held.status == "suspect_pending"
    assert client.patch("/api/sources/cur", json={"series": ["A"]}).status_code == 200
    db_session.expire_all()
    assert db_session.get(Run, held.id).status == "superseded"
    assert db_session.scalar(select(func.count()).select_from(PendingChange)) == 0


def test_approved_held_run_baselines_new_series(cur, db_session, client):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    src.config = {**src.config, "series": ["A", "B", "C"]}
    db_session.flush()
    conn.values = {"A": 3.0, "C": 4.0}
    held = pipeline.run_source(sf, "cur", force_hold=True)
    assert held.status == "suspect_pending"
    assert db_session.scalar(select(func.count()).select_from(PendingChange).where(
        PendingChange.run_id == held.id)) == 1  # A altered; C is a silent baseline
    run = pipeline.approve_run(sf, held.id)
    assert run.status == "ok" and run.altered == 1
    assert db_session.scalar(select(func.count()).select_from(Change).where(
        Change.dataset == "C")) == 0
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A", "B", "C"]


def test_missing_series_seen_falls_back_to_stored_datasets(cur, db_session):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    src.config = {"series": ["A", "B", "C"]}  # series_seen lost
    db_session.flush()
    conn.values = {"B": 2.0}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "ok" and (run.added, run.altered) == (0, 1)


# --- PATCH validation ------------------------------------------------------------------------

def test_patch_series_rejected_for_non_curated(client, db_session, monkeypatch):
    db_session.add(Source(slug="fake", name="Fake", area="test", access="manual"))
    db_session.flush()
    monkeypatch.setitem(registry.CONNECTORS, "fake", FakeConnector())
    r = client.patch("/api/sources/fake", json={"series": ["A"]})
    assert r.status_code == 422 and "series" in r.json()["detail"]


@pytest.mark.parametrize("ids", [[], [""], ["x" * 201], ["é"], [f"s{i}" for i in range(501)]])
def test_patch_series_validation(cur, client, ids):
    r = client.patch("/api/sources/cur", json={"series": ids})
    assert r.status_code == 422


def test_patch_series_null_resets_to_defaults(cur, db_session, client):
    src, conn, sf = cur
    client.patch("/api/sources/cur", json={"series": ["A", "C"]})
    pipeline.run_source(sf, "cur")
    r = client.patch("/api/sources/cur", json={"series": None})
    assert r.status_code == 200 and r.json()["series"] == ["A", "B"]
    db_session.expire_all()
    assert "series" not in db_session.get(Source, src.id).config
    assert set(_points(db_session, src.id)) == {"A"}  # C was dropped by the reset


def test_patch_series_409_while_running(cur, db_session, client, held_lock):
    src, conn, sf = cur
    held_lock(src.id)
    r = client.patch("/api/sources/cur", json={"series": ["A"]})
    assert r.status_code == 409
    assert r.json()["detail"] == "a check is running for this source; try again when it finishes"


def test_patch_series_keeps_other_config(cur, db_session, client):
    src, conn, sf = cur
    src.config = {"email": "x@example.org"}
    db_session.flush()
    client.patch("/api/sources/cur", json={"series": ["B"]})
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["email"] == "x@example.org"


def test_sources_list_reports_series(cur, client, db_session, monkeypatch):
    db_session.add(Source(slug="fake", name="Fake", area="test", access="manual"))
    db_session.flush()
    monkeypatch.setitem(registry.CONNECTORS, "fake", FakeConnector())
    client.patch("/api/sources/cur", json={"series": ["B", "Z"]})
    by = {s["slug"]: s for s in client.get("/api/sources").json()}
    assert by["cur"]["supports_series"] is True
    assert by["cur"]["series"] == ["B", "Z"] and by["cur"]["default_series"] == ["A", "B"]
    assert by["fake"]["supports_series"] is False
    assert by["fake"]["series"] is None and by["fake"]["default_series"] is None


# --- keys: requires_key and pre-existing keys (M9) ----------------------------------------------

class NeedsKey(FakeConnector):
    credential_hosts = ("api.example.com",)
    requires_key = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self.downloads = 0

    def download(self, client, dest):
        self.downloads += 1
        if self.fail_download:
            raise RuntimeError("boom download")
        client.get("https://api.example.com/data")
        dest.write_text("raw")


class Recorder:
    def __init__(self):
        self.runs = []

    def notify_run(self, run, source, top, streak, extras=None):
        self.runs.append((run.status, run.error, streak))


def _mk_key(db_session, name="K"):
    row = Credential(name=name, kind="header", header_name="X-Key",
                     secret_enc=creds.encrypt("sk-test-secret"))
    db_session.add(row)
    db_session.flush()
    return row


@pytest.fixture
def keyed(db_session, session_factory, monkeypatch):
    src = Source(slug="fake", name="Fake", area="test", access="manual")
    db_session.add(src)
    db_session.flush()
    conn = NeedsKey(rows=[RawRow("d", "i", "AT", "2025", 1)])
    monkeypatch.setitem(registry.CONNECTORS, "fake", conn)
    return src, conn, session_factory


@respx.mock
def test_requires_key_without_key_fails_before_any_request(keyed, db_session):
    src, conn, sf = keyed
    route = respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    rec = Recorder()
    run = pipeline.run_source(sf, "fake", notifier=rec)
    assert run.status == "failed"
    assert run.error == pipeline.NEEDS_KEY
    assert run.error == "needs a key: add one in Settings → Keys and pick it for this source"
    assert conn.downloads == 0 and not route.called
    assert rec.runs == [("failed", pipeline.NEEDS_KEY, 0)]  # not a fetch failure streak


@respx.mock
def test_requires_key_with_key_runs(keyed, db_session):
    src, conn, sf = keyed
    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    src.credential_id = _mk_key(db_session).id
    db_session.flush()
    run = pipeline.run_source(sf, "fake")
    assert run.status == "baseline", run.error
    assert run.keyed is True


def test_requires_key_from_raw_needs_no_key(keyed, db_session, tmp_path):
    src, conn, sf = keyed
    raw = tmp_path / "in.json"
    raw.write_text("raw")
    run = pipeline.run_source(sf, "fake", from_raw=raw)
    assert run.status == "baseline" and run.keyed is False


@respx.mock
def test_preexisting_key_first_keyed_run_is_a_key_baseline(keyed, db_session):
    """M9: a key set while the connector sent no keys; the first keyed run is silent."""
    src, conn, sf = keyed
    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    conn.credential_hosts, conn.requires_key = (), False  # an older connector version
    src.credential_id = _mk_key(db_session).id
    db_session.flush()
    first = pipeline.run_source(sf, "fake")
    assert first.status == "baseline" and first.keyed is False
    db_session.expire_all()
    assert db_session.get(Source, src.id).needs_baseline is False

    conn.credential_hosts, conn.requires_key = ("api.example.com",), True  # now keyed
    conn.rows = [RawRow("d", "i", "AT", "2025", 2), RawRow("d", "i", "BE", "2025", 3)]
    run = pipeline.run_source(sf, "fake")
    assert run.status == "baseline", run.error
    assert run.keyed is True
    assert _changes(db_session, src.id) == 0
    db_session.expire_all()
    s = db_session.get(Source, src.id)
    assert s.needs_baseline is False and s.needs_baseline_at is not None

    conn.rows = [RawRow("d", "i", "AT", "2025", 5), RawRow("d", "i", "BE", "2025", 3)]
    run = pipeline.run_source(sf, "fake")
    assert run.status == "ok" and run.altered == 1


@respx.mock
def test_failed_keyed_run_does_not_count_as_keyed_history(keyed, db_session):
    src, conn, sf = keyed
    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    conn.credential_hosts, conn.requires_key = (), False
    src.credential_id = _mk_key(db_session).id
    db_session.flush()
    pipeline.run_source(sf, "fake")
    conn.credential_hosts = ("api.example.com",)
    conn.fail_download = True
    assert pipeline.run_source(sf, "fake").status == "failed"
    conn.fail_download = False
    conn.rows = [RawRow("d", "i", "AT", "2025", 9)]
    run = pipeline.run_source(sf, "fake")
    assert run.status == "baseline" and run.keyed is True
    assert _changes(db_session, src.id) == 0


def test_runs_keyed_column_migration(db_session):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from tests.test_schema_plan2 import _load_migration

    mod = _load_migration("0012_runs_keyed.py", "m0012")
    has = text("SELECT 1 FROM information_schema.columns WHERE table_name = 'runs' "
               "AND column_name = 'keyed'")
    with Operations.context(MigrationContext.configure(db_session.connection())):
        mod.downgrade()
        assert db_session.execute(has).first() is None
        mod.upgrade()
        assert db_session.execute(has).first() is not None


# --- fix round: no-key alerts, backstop, from_raw, reorder ----------------------------------------

def test_sync_sources_creates_keyed_connector_disabled(db_session, monkeypatch):
    monkeypatch.setitem(registry.CONNECTORS, "fake", NeedsKey())
    monkeypatch.setitem(registry.CONNECTORS, "cur", CuratedFake())
    registry.sync_sources(db_session)
    rows = dict(db_session.execute(select(Source.slug, Source.enabled)
                                   .where(Source.slug.in_(("fake", "cur")))).all())
    assert rows == {"fake": False, "cur": True}
    db_session.execute(text("UPDATE sources SET enabled = true WHERE slug = 'fake'"))
    registry.sync_sources(db_session)  # an existing row keeps its value
    assert db_session.scalar(select(Source.enabled).where(Source.slug == "fake")) is True


@respx.mock
def test_needs_key_alerts_only_on_transition(keyed, db_session):
    src, conn, sf = keyed
    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    rec = Recorder()
    assert pipeline.run_source(sf, "fake", notifier=rec).status == "failed"
    assert pipeline.run_source(sf, "fake", notifier=rec).status == "failed"
    assert rec.runs == [("failed", pipeline.NEEDS_KEY, 0)]
    # a key fixes it; losing it again alerts again
    key = _mk_key(db_session)
    src.credential_id = key.id
    db_session.flush()
    assert pipeline.run_source(sf, "fake", notifier=rec).status == "baseline"
    src.credential_id = None
    db_session.flush()
    pipeline.run_source(sf, "fake", notifier=rec)
    assert [r[0] for r in rec.runs] == ["failed", "baseline", "failed"]


@respx.mock
def test_needs_key_runs_do_not_count_toward_failure_streak(keyed, db_session, client):
    src, conn, sf = keyed
    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200))
    src.credential_id = _mk_key(db_session).id
    db_session.flush()
    conn.fail_download = True
    rec = Recorder()
    pipeline.run_source(sf, "fake", notifier=rec)  # a real failure
    src.credential_id = None
    db_session.flush()
    pipeline.run_source(sf, "fake", notifier=rec)  # needs a key
    pipeline.run_source(sf, "fake", notifier=rec)  # needs a key, silent
    src.credential_id = _mk_key(db_session, "K2").id
    db_session.flush()
    pipeline.run_source(sf, "fake", notifier=rec)  # a real failure again
    assert [(r[0], r[2]) for r in rec.runs] == [("failed", 1), ("failed", 0), ("failed", 2)]
    by = {s["slug"]: s for s in client.get("/api/sources").json()}
    assert by["fake"]["failing_streak"] == 2 and by["fake"]["needs_key"] is False
    src.credential_id = None
    db_session.flush()
    pipeline.run_source(sf, "fake")
    by = {s["slug"]: s for s in client.get("/api/sources").json()}
    assert by["fake"]["needs_key"] is True and by["fake"]["failing_streak"] == 2


def test_series_with_no_rows_makes_run_incomplete(cur, db_session):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    conn.silent = {"B"}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change" and run.removed == 0
    assert run.error.startswith("incomplete: 1 of 2 series failed: B (no rows)")
    assert set(_points(db_session, src.id)) == {"A", "B"}
    assert _changes(db_session, src.id) == 0
    conn.silent = {"A", "B"}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "failed" and "all 2 series failed" in run.error


def test_series_with_no_rows_backstop_on_approve(cur, db_session):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    conn.silent, conn.values = {"B"}, {"A": 4.0}
    held = pipeline.run_source(sf, "cur", force_hold=True)
    assert held.status == "suspect_pending"
    assert db_session.scalar(select(func.count()).select_from(PendingChange).where(
        PendingChange.run_id == held.id, PendingChange.change_type == "removed")) == 0
    run = pipeline.approve_run(sf, held.id)
    assert run.status == "ok" and (run.altered, run.removed) == (1, 0)
    assert "B (no rows)" in run.error
    assert "B" in _points(db_session, src.id)


def test_from_raw_reparse_does_not_resurrect_removed_series(cur, db_session, client):
    src, conn, sf = cur
    first = pipeline.run_source(sf, "cur")
    client.patch("/api/sources/cur", json={"series": ["A"]})
    run = pipeline.run_source(sf, "cur", from_raw=first.raw_path)
    assert run.status == "no_change", run.error
    assert set(_points(db_session, src.id)) == {"A"}
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A"]


def test_reorder_only_series_edit_supersedes_nothing(cur, db_session, client):
    src, conn, sf = cur
    pipeline.run_source(sf, "cur")
    conn.values = {"A": 9.0}
    held = pipeline.run_source(sf, "cur", force_hold=True)
    r = client.patch("/api/sources/cur", json={"series": ["B", "A"]})
    assert r.status_code == 200 and r.json()["series"] == ["B", "A"]
    db_session.expire_all()
    assert db_session.get(Run, held.id).status == "suspect_pending"


def test_from_raw_stale_file_missing_current_series_is_incomplete(cur, db_session, client):
    """A --from-raw re-parse of a file fetched before a series was added must not read the
    series' stored rows as removed: the backstop checks the current list."""
    src, conn, sf = cur
    old = pipeline.run_source(sf, "cur")  # raw file lists A, B
    client.patch("/api/sources/cur", json={"series": ["A", "B", "C"]})
    assert pipeline.run_source(sf, "cur").status == "no_change"
    run = pipeline.run_source(sf, "cur", from_raw=old.raw_path)
    assert run.removed == 0 and _changes(db_session, src.id) == 0
    assert run.error.startswith("incomplete: 1 of 3 series failed: C (no rows)")
    assert set(_points(db_session, src.id)) == {"A", "B", "C"}


# --- review wave M4: removals scoped per failed series ---------------------------------------

B_COUNTRIES = ("AT", "BE", "CZ", "DE", "EE", "FI")


class MultiFake(CuratedFake):
    """Several countries per series: rows[s] = {country: value}."""

    def __init__(self):
        super().__init__()
        # B is big enough that one removal stays under the 20 % removal guard
        self.rows = {"A": {"AT": 1.0, "BE": 2.0}, "B": {c: 3.0 for c in B_COUNTRIES}}

    def download(self, client, dest, series):
        self.requested.append(list(series))
        data = {s: self.rows.get(s, {"AT": 1.0}) for s in series if s not in self.missing}
        failed = {s: "unknown id" for s in series if s in self.missing}
        dest.write_text(json.dumps({"series": list(series), "data": data, "failed": failed}))

    def parse(self, raw):
        doc = json.loads(raw.read_text())
        rows = [RawRow(dataset=s, indicator=f"{s}.v", country=c, period="2025", value=v)
                for s, by in doc["data"].items() for c, v in by.items()]
        result = ParseResult(rows=rows, complete=True,
                             indicators=[IndicatorMeta(code=f"{s}.v", name=s) for s in doc["series"]])
        return curated.apply_series_failures(result, doc["failed"], doc["series"])


@pytest.fixture
def multi(db_session, session_factory, monkeypatch):
    src = Source(slug="cur", name="Curated", area="economic", access="api")
    db_session.add(src)
    db_session.flush()
    conn = MultiFake()
    monkeypatch.setitem(registry.CONNECTORS, "cur", conn)
    return src, conn, session_factory


def _keys(db_session, sid):
    return set(db_session.execute(select(DataPoint.dataset, DataPoint.country)
                                  .where(DataPoint.source_id == sid)).all())


def test_typo_series_keeps_its_rows_while_another_series_removal_applies(multi, db_session, client):
    src, conn, sf = multi
    conn.rows["C"] = {"AT": 5.0}
    client.patch("/api/sources/cur", json={"series": ["A", "B", "C"]})
    assert pipeline.run_source(sf, "cur").status == "baseline"
    # C is now a typo'd/failing id; A lost BE (a real removal); B unchanged
    conn.missing = {"C"}
    conn.rows["A"] = {"AT": 1.0}
    run = pipeline.run_source(sf, "cur")
    assert run.status == "ok" and (run.added, run.altered, run.removed) == (0, 0, 1)
    assert run.error.startswith("incomplete: 1 of 3 series failed: C (unknown id)")
    assert _keys(db_session, src.id) == {("A", "AT"), ("C", "AT"), *(("B", c) for c in B_COUNTRIES)}
    removed = db_session.execute(select(Change.dataset, Change.country)
                                 .where(Change.source_id == src.id)).all()
    assert removed == [("A", "BE")]


def test_backstop_no_rows_series_also_scoped(multi, db_session):
    src, conn, sf = multi
    conn.rows = {"A": {"AT": 1.0, "BE": 2.0, "CZ": 1.0, "DE": 1.0, "EE": 1.0, "FI": 1.0,
                       "FR": 1.0}, "B": {c: 3.0 for c in B_COUNTRIES}}
    pipeline.run_source(sf, "cur")
    conn.rows = {"A": {c: 1.0 for c in ("AT", "CZ", "DE", "EE", "FI", "FR")}, "B": {}}
    run = pipeline.run_source(sf, "cur")  # B silently empty; A lost BE
    assert run.status == "ok" and run.removed == 1 and "B (no rows)" in run.error
    assert ("A", "BE") not in _keys(db_session, src.id)
    assert {("B", c) for c in B_COUNTRIES} <= _keys(db_session, src.id)


def test_backstop_and_connector_failures_merge_into_one_warning(multi, db_session, client):
    src, conn, sf = multi
    conn.rows["C"] = {"AT": 5.0}
    client.patch("/api/sources/cur", json={"series": ["A", "B", "C"]})
    pipeline.run_source(sf, "cur")
    conn.missing = {"C"}
    conn.rows["B"] = {}
    run = pipeline.run_source(sf, "cur")
    assert run.error.startswith("incomplete: 2 of 3 series failed: ")
    assert run.error.count("incomplete:") == 1
    assert "C (unknown id)" in run.error and "B (no rows)" in run.error


def test_every_series_failing_still_fails_the_run(multi, db_session):
    src, conn, sf = multi
    pipeline.run_source(sf, "cur")
    conn.missing = {"A"}
    conn.rows["B"] = {}  # A fails in the connector, B in the backstop
    run = pipeline.run_source(sf, "cur")
    assert run.status == "failed" and "all 2 series failed" in run.error
    assert len(_keys(db_session, src.id)) == 2 + len(B_COUNTRIES)


def test_scoped_removals_still_meet_the_removal_guard(multi, db_session, client):
    src, conn, sf = multi
    conn.rows = {"A": {c: 1.0 for c in "ABCDEFGHIJ"}, "B": {"AT": 1.0}, "C": {"AT": 1.0}}
    client.patch("/api/sources/cur", json={"series": ["A", "B", "C"]})
    pipeline.run_source(sf, "cur")
    conn.missing = {"C"}
    conn.rows["A"] = {"A": 1.0}  # 9 of A's 10 rows gone: over the safety limit
    run = pipeline.run_source(sf, "cur")
    assert run.status == "suspect_pending"
    assert len(_keys(db_session, src.id)) == 12
    approved = pipeline.approve_run(sf, run.id)
    assert approved.removed == 9
    assert ("C", "AT") in _keys(db_session, src.id)


def test_connector_already_incomplete_is_not_scoped():
    r = ParseResult(rows=[], complete=False, indicators=[])
    curated.apply_series_failures(r, {"B": "HTTP 404"}, ["A", "B"])
    assert r.complete is False and r.failed_series is None


# --- review wave I1: a release run that is also incomplete -----------------------------------

class ReleaseCurated(CuratedFake):
    baseline_on_new_vintage = True

    def __init__(self):
        super().__init__()
        self.vintage = "v1"

    def parse(self, raw):
        result = super().parse(raw)
        result.vintage = self.vintage
        return result


def test_failed_series_in_a_release_run_rebaselines_silently_later(db_session, session_factory,
                                                                    monkeypatch):
    src = Source(slug="cur", name="Curated", area="economic", access="api")
    db_session.add(src)
    db_session.flush()
    conn = ReleaseCurated()
    monkeypatch.setitem(registry.CONNECTORS, "cur", conn)
    sf = session_factory
    assert pipeline.run_source(sf, "cur").status == "baseline"  # v1: A=1, B=1
    conn.vintage, conn.values, conn.missing = "v2", {"A": 2.0}, {"B"}
    run = pipeline.run_source(sf, "cur")  # release v2; B failed and keeps its v1 value
    assert run.status == "baseline" and "new release v2" in run.error
    assert "B (HTTP 404)" in run.error
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A"]
    conn.missing, conn.values = set(), {"A": 2.0, "B": 7.0}  # B back with restated history
    run = pipeline.run_source(sf, "cur")
    assert run.status == "no_change" and run.altered == 0 and _changes(db_session, src.id) == 0
    assert _points(db_session, src.id)["B"] == 7
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series_seen"] == ["A", "B"]
    conn.values = {"A": 2.0, "B": 8.0}  # from then on B alerts as usual
    assert pipeline.run_source(sf, "cur").altered == 1
