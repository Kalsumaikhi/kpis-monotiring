"""Final whole-branch review fix wave (Plan 3b)."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text

from app.api import deps
from app.api.main import create_app
from app.config import get_settings
from app.connectors import registry
from app.core import pipeline
from app.core.canonical import RawRow
from app.models import Run, Source
from tests.conftest import FakeConnector, api_client

SIPRI_AT = ("Information from the Stockholm International Peace Research Institute (SIPRI) "
            "Arms Transfers Database, https://www.sipri.org/databases/armstransfers")
SIPRI_MILEX = ("Information from the Stockholm International Peace Research Institute (SIPRI) "
               "Military Expenditure Database, https://doi.org/10.55163/CQGC9685")


@pytest.fixture
def client(db_session, session_factory, monkeypatch):
    monkeypatch.setattr(get_settings(), "dashboard_password", "secret")
    app = create_app()
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.get_session_factory] = lambda: session_factory
    c = api_client(app)
    c.auth = ("u", "secret")
    return c


def _now():
    return datetime.now(timezone.utc)


# --- I2: the Incomplete badge reads past the leading markers ---------------------------------

def test_incomplete_badge_sees_past_release_and_skip_markers(client, db_session):
    srcs = {}
    for slug in ("rel", "skip", "plain", "none"):
        srcs[slug] = Source(slug=slug, name=slug, area="a", access="manual")
        db_session.add(srcs[slug])
    db_session.flush()
    errors = {
        "rel": f"{pipeline.NEW_RELEASE} v2: values restated, stored as a baseline; "
               "incomplete: 1 of 2 series failed: X (HTTP 504)",
        "skip": f"{pipeline.SKIPPED_DELETIONS}: 9 rows missing (over the safety limit); "
                f"{pipeline.NEW_RELEASE} v2: values restated, stored as a baseline; "
                "incomplete: MPI table download failed (HTTP 404)",
        "plain": "incomplete: sheet missing",
        "none": f"{pipeline.NEW_RELEASE} v2: values restated, stored as a baseline",
    }
    for slug, err in errors.items():
        db_session.add(Run(source_id=srcs[slug].id, status="baseline", finished_at=_now(),
                           error=err))
    db_session.flush()
    items = {i["slug"]: i for i in client.get("/api/sources").json()}
    assert {s: items[s]["incomplete"] for s in srcs} == {
        "rel": True, "skip": True, "plain": True, "none": False}


def test_is_incomplete_helper():
    assert pipeline.is_incomplete("incomplete: x")
    assert pipeline.is_incomplete(f"{pipeline.NEW_RELEASE} v: values restated; incomplete: x")
    assert not pipeline.is_incomplete(None)
    assert not pipeline.is_incomplete("MPI countries without an ISO3 code")


# --- I3: licensed sources are created disabled -----------------------------------------------

@pytest.mark.parametrize("slug", ["sipri-milex", "sipri-at", "whr"])
def test_licensed_connectors_declare_it(slug):
    assert registry.CONNECTORS[slug].requires_licence is True


class NeedsLicence(FakeConnector):
    requires_licence = True


def test_sync_sources_creates_licensed_connector_disabled(db_session, monkeypatch):
    monkeypatch.setitem(registry.CONNECTORS, "fake", NeedsLicence())
    registry.sync_sources(db_session)
    assert db_session.scalar(select(Source.enabled).where(Source.slug == "fake")) is False
    db_session.execute(text("UPDATE sources SET enabled = true WHERE slug = 'fake'"))
    registry.sync_sources(db_session)  # an existing row keeps its value
    assert db_session.scalar(select(Source.enabled).where(Source.slug == "fake")) is True


def test_api_reports_needs_licence(client, db_session):
    db_session.add(Source(slug="sipri-at", name="SIPRI AT", area="military", access="api",
                          enabled=False))
    db_session.add(Source(slug="whr", name="WHR", area="social", access="url", enabled=True))
    db_session.add(Source(slug="uis", name="UIS", area="cultural", access="api", enabled=False))
    db_session.flush()
    items = {i["slug"]: i for i in client.get("/api/sources").json()}
    assert items["sipri-at"]["needs_licence"] is True
    assert items["whr"]["needs_licence"] is False  # enabled: the user holds it
    assert items["uis"]["needs_licence"] is False  # no licence needed


# --- I4: SIPRI attribution wording -----------------------------------------------------------

def test_sipri_attribution_is_the_required_wording():
    assert registry.CONNECTORS["sipri-at"].attribution == SIPRI_AT
    assert registry.CONNECTORS["sipri-milex"].attribution == SIPRI_MILEX


# --- M1/M3: release note and from_raw --------------------------------------------------------

class ReleaseConnector(FakeConnector):
    baseline_on_new_vintage = True

    def __init__(self):
        super().__init__()
        self.vintage = "v1"

    def parse(self, raw):
        result = super().parse(raw)
        result.vintage = self.vintage
        return result


@pytest.fixture
def rel(db_session, session_factory, monkeypatch):
    src = Source(slug="fake", name="Fake", area="test", access="api")
    db_session.add(src)
    db_session.flush()
    conn = ReleaseConnector()
    monkeypatch.setitem(registry.CONNECTORS, "fake", conn)
    return src, conn, session_factory


def _raw(country, value):
    return RawRow("d", "i", country, "2020", value)


def test_release_note_never_contains_the_marker_separator(rel):
    src, conn, sf = rel
    conn.rows = [_raw("AT", 1)]
    pipeline.run_source(sf, "fake")
    conn.vintage = "A; B"
    conn.rows = [_raw("AT", 2)]
    run = pipeline.run_source(sf, "fake")
    assert run.status == "baseline"
    assert run.error == f"{pipeline.NEW_RELEASE} A, B: values restated, stored as a baseline"


def test_from_raw_is_never_a_release_baseline(rel):
    src, conn, sf = rel
    conn.rows = [_raw("AT", 1)]
    first = pipeline.run_source(sf, "fake")
    conn.vintage = "v2"
    conn.rows = [_raw("AT", 2)]
    run = pipeline.run_source(sf, "fake", from_raw=first.raw_path)
    assert run.status == "ok" and run.altered == 1


# --- M8: weekly schedules --------------------------------------------------------------------

def test_weekly_default_crons_are_staggered_and_away_from_3am():
    slugs = ("who-gho", "undp-hdr", "owid", "uis", "sipri-at")
    crons = {s: registry.CONNECTORS[s].default_cron for s in slugs}
    times = set()
    for s, cron in crons.items():
        minute, hour, dom, month, dow = cron.split()
        assert dom == "*" and month == "*" and dow.isdigit(), s  # weekly
        assert int(hour) != 3 and minute not in ("0", "30"), s
        times.add((dow, hour))
    assert len(times) == len(slugs)


# --- M9: Needs a key clears as soon as a key is picked ---------------------------------------

def test_needs_key_clears_when_a_key_is_picked(client, db_session):
    from app.models import Credential
    src = Source(slug="fred", name="FRED", area="economic", access="api")
    db_session.add(src)
    db_session.flush()
    db_session.add(Run(source_id=src.id, status="failed", finished_at=_now(),
                       error=pipeline.NEEDS_KEY))
    db_session.flush()
    assert {i["slug"]: i for i in client.get("/api/sources").json()}["fred"]["needs_key"] is True
    cred = Credential(name="k", kind="query", secret_enc=b"x", param_name="api_key")
    db_session.add(cred)
    db_session.flush()
    src.credential_id = cred.id
    db_session.flush()
    assert {i["slug"]: i for i in client.get("/api/sources").json()}["fred"]["needs_key"] is False


# --- M10: redact first, then truncate --------------------------------------------------------

def test_safe_error_redacts_before_truncating():
    url = "https://h.example/" + "S" * 3000
    msg = pipeline._safe_error(RuntimeError("x" * 1990 + " " + url))
    assert "SSS" not in msg and len(msg) <= 2000


def test_fail_redacts_secret_before_truncating(rel, db_session):
    from app import credentials as creds
    secret = "TOPSECRETVALUE1234"
    cred = creds.Credential(id=1, name="k", kind="header", header_name="X-Key", prefix=None,
                            param_name=None, username=None, secret=secret)
    run = Run(source_id=rel[0].id, status="running")
    db_session.add(run)
    db_session.commit()  # _fail rolls back first
    out = pipeline._fail(db_session, run.id, RuntimeError("y" * 1980 + secret), cred)
    assert "TOPSEC" not in out.error
