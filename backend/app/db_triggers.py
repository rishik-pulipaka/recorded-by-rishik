"""DB-level append-only protection for booking_events.

The SQLAlchemy mapper events in app.models.booking stop application code
from updating/deleting audit rows; these triggers stop everything else
(psql, ad-hoc scripts, bulk statements). The same SQL is duplicated in
Alembic migration 002 on purpose (migrations must not import app code).
"""

import logging
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger(__name__)

_PG_FUNCTION = """
CREATE OR REPLACE FUNCTION booking_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'booking_events is append-only';
END;
$$ LANGUAGE plpgsql;
"""
_PG_TRIGGER_EXISTS = "SELECT 1 FROM pg_trigger WHERE tgname = 'booking_events_append_only_trg' AND NOT tgisinternal"
_PG_TRIGGER = """
CREATE TRIGGER booking_events_append_only_trg
BEFORE UPDATE OR DELETE ON booking_events
FOR EACH ROW EXECUTE FUNCTION booking_events_append_only();
"""
_SQLITE_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS booking_events_no_update
    BEFORE UPDATE ON booking_events
    BEGIN SELECT RAISE(ABORT, 'booking_events is append-only'); END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS booking_events_no_delete
    BEFORE DELETE ON booking_events
    BEGIN SELECT RAISE(ABORT, 'booking_events is append-only'); END;
    """,
)


def install_booking_event_triggers(conn: Connection) -> None:
    """Idempotently create the append-only triggers (table must exist)."""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        conn.execute(text(_PG_FUNCTION))
        if conn.execute(text(_PG_TRIGGER_EXISTS)).first() is None:
            conn.execute(text(_PG_TRIGGER))
    elif dialect == "sqlite":
        for ddl in _SQLITE_TRIGGERS:
            conn.execute(text(ddl))


def ensure_booking_event_triggers(engine: Engine) -> None:
    """Best-effort install at startup, for databases built by create_all()."""
    try:
        with engine.begin() as conn:
            install_booking_event_triggers(conn)
    except Exception:
        logger.warning("Could not install booking_events append-only triggers", exc_info=True)
