from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.connectors.base import Connector

CONNECTORS: dict[str, Connector] = {}


def get_connector(slug: str) -> Connector:
    try:
        return CONNECTORS[slug]
    except KeyError:
        raise KeyError(f"unknown connector: {slug}") from None


def resolve_connector(session: Session, slug: str) -> Connector:
    """Static connector by slug, else a WatchConnector for a DB source with access='watch'."""
    if slug in CONNECTORS:
        return CONNECTORS[slug]
    from app.connectors.watch.connector import WatchConnector
    from app.models import Source

    row = session.execute(
        select(Source.id, Source.name, Source.access).where(Source.slug == slug)
    ).first()
    if row is None or row.access != "watch":
        raise KeyError(f"unknown connector: {slug}")
    return WatchConnector(row.id, slug, row.name, sessionmaker(bind=session.get_bind()))


def sync_sources(session: Session) -> None:
    """Upsert one sources row per connector; cron and enabled of existing rows stay. A new
    connector with requires_key or requires_licence is created disabled, and one with
    default_cron gets that schedule (others the column default)."""
    for c in CONNECTORS.values():
        cron = getattr(c, "default_cron", None)
        cols = "slug, name, area, access, enabled" + (", cron" if cron else "")
        vals = ":slug, :name, :area, :access, :enabled" + (", :cron" if cron else "")
        session.execute(
            text(
                f"""
                INSERT INTO sources ({cols})
                VALUES ({vals})
                ON CONFLICT (slug) DO UPDATE
                SET name = EXCLUDED.name, area = EXCLUDED.area, access = EXCLUDED.access
                """
            ),
            # A source that needs the user's key starts disabled: it can't run until a key is
            # picked, and a daily "needs a key" failure helps no one. A source that needs the
            # user's own licence or permission starts disabled too: the user enables it.
            {"slug": c.slug, "name": c.name, "area": c.area, "access": c.access,
             "enabled": not (getattr(c, "requires_key", False)
                             or getattr(c, "requires_licence", False)),
             "cron": cron},
        )
    session.commit()


def _register() -> None:
    # imported here: connector modules import app.connectors.base, not this module
    from app.connectors.acled import Acled
    from app.connectors.fred import Fred
    from app.connectors.imf_weo import ImfWeo
    from app.connectors.oecd import Oecd
    from app.connectors.owid import Owid
    from app.connectors.sipri_at import SipriArmsTransfers
    from app.connectors.sipri_milex import SipriMilex
    from app.connectors.ucdp_ged import UcdpGed
    from app.connectors.uis import Uis
    from app.connectors.unctad import Unctad
    from app.connectors.undp_hdr import UndpHdr
    from app.connectors.who_gho import WhoGho
    from app.connectors.whr import Whr
    from app.connectors.worldbank_wdi import WorldBankWDI

    for c in (WorldBankWDI(), ImfWeo(), SipriMilex(), SipriArmsTransfers(), UcdpGed(),
              Acled(), Fred(), UndpHdr(), Owid(), Whr(), Oecd(), Unctad(), WhoGho(), Uis()):
        CONNECTORS[c.slug] = c


_register()
