"""Alembic migration 002 on SQLite: upgrade/downgrade, idempotency, schema parity.

(Postgres-specific DDL — the plpgsql trigger — can't run on SQLite; the
SQLite triggers exercise the same code path and the model-level indexes and
columns are compared against a fresh create_all() database.)
"""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlmodel import SQLModel, create_engine

import app.models  # noqa: F401  (register tables)

BACKEND = Path(__file__).resolve().parent.parent
NEW_COLUMNS = {
    "pricing_rules": {"slug"},
    "quotes": {"service_date"},
    "bookings": {"idempotency_key", "request_fingerprint"},
    "deliverables": {"s3_key", "original_filename", "content_type", "size_bytes"},
}
NEW_INDEXES = {
    "pricing_rules": {"ix_pricing_rules_slug"},
    "bookings": {"ix_bookings_idempotency_key", "ix_bookings_start_time", "ix_bookings_status"},
    "deliverables": {"ix_deliverables_s3_key"},
}


@pytest.fixture()
def alembic_cfg(monkeypatch):
    def make(url):
        monkeypatch.setenv("DATABASE_URL", url)
        cfg = Config(str(BACKEND / "alembic.ini"))
        cfg.set_main_option("script_location", str(BACKEND / "alembic"))
        return cfg

    return make


def _fresh_db(path):
    eng = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(eng)
    return eng


def _old_db(path):
    """Schema as of migration 001 (before the new columns/indexes/triggers)."""
    eng = _fresh_db(path)
    with eng.begin() as c:
        for names in NEW_INDEXES.values():
            for name in names:
                c.execute(sa.text(f"DROP INDEX IF EXISTS {name}"))
        for table, cols in NEW_COLUMNS.items():
            if table == "deliverables":
                continue
            for col in cols:
                c.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN {col}"))
        c.execute(sa.text("DROP TABLE deliverables"))
        c.execute(sa.text(
            "CREATE TABLE deliverables (id CHAR(32) NOT NULL, booking_id CHAR(32) NOT NULL, "
            "gallery_url VARCHAR NOT NULL, notes VARCHAR, delivered_at DATETIME NOT NULL, "
            "PRIMARY KEY (id), FOREIGN KEY(booking_id) REFERENCES bookings (id))"
        ))
        c.execute(sa.text("CREATE UNIQUE INDEX ix_deliverables_booking_id ON deliverables (booking_id)"))
    return eng


def _schema(eng):
    insp = sa.inspect(eng)
    return {
        t: ({c["name"]: c["nullable"] for c in insp.get_columns(t)}, {i["name"]: bool(i["unique"]) for i in insp.get_indexes(t)})
        for t in sorted(insp.get_table_names())
        if t != "alembic_version"
    }


def _trigger_names(eng):
    with eng.connect() as c:
        return {r[0] for r in c.execute(sa.text("SELECT name FROM sqlite_master WHERE type='trigger'"))}


def test_upgrade_from_old_schema_matches_fresh_create_all(tmp_path, alembic_cfg):
    old = _old_db(tmp_path / "old.db")
    assert "slug" not in _schema(old)["pricing_rules"][0]
    cfg = alembic_cfg(f"sqlite:///{tmp_path / 'old.db'}")
    command.stamp(cfg, "001_string_package_id")
    command.upgrade(cfg, "head")

    fresh = _fresh_db(tmp_path / "fresh.db")
    assert _schema(old) == _schema(fresh)
    assert _schema(old)["deliverables"][0]["gallery_url"] is True  # nullable now
    assert _schema(old)["deliverables"][1]["ix_deliverables_s3_key"] is True  # unique
    assert _schema(old)["bookings"][1]["ix_bookings_idempotency_key"] is True
    assert _trigger_names(old) == {"booking_events_no_update", "booking_events_no_delete"}


def test_upgrade_is_idempotent_on_create_all_database(tmp_path, alembic_cfg):
    eng = _fresh_db(tmp_path / "fresh.db")
    before = _schema(eng)
    cfg = alembic_cfg(f"sqlite:///{tmp_path / 'fresh.db'}")
    command.stamp(cfg, "001_string_package_id")
    command.upgrade(cfg, "head")
    assert _schema(eng) == before
    assert _trigger_names(eng) == {"booking_events_no_update", "booking_events_no_delete"}
    # Running the migration body again (already at head) is a no-op
    command.downgrade(cfg, "001_string_package_id")
    command.upgrade(cfg, "head")
    assert _schema(eng) == before


def test_upgrade_preserves_existing_rows(tmp_path, alembic_cfg):
    eng = _old_db(tmp_path / "old.db")
    with eng.begin() as c:
        c.execute(sa.text("INSERT INTO users (id, clerk_id, email, name, role, created_at, updated_at) "
                          "VALUES ('u1','c','a@b.c','n','client','2026-01-01','2026-01-01')"))
        c.execute(sa.text("INSERT INTO bookings (id, client_id, shoot_type, package_id, start_time, end_time, location, "
                          "status, quote_total, deposit_amount, balance_paid, created_at, updated_at) VALUES "
                          "('b1','u1','headshots','headshot-basic','2026-11-20','2026-11-20','x','pending_confirmation',65,0,0,'2026-01-01','2026-01-01')"))
        c.execute(sa.text("INSERT INTO deliverables (id, booking_id, gallery_url, delivered_at) VALUES ('d1','b1','https://g.example/1','2026-01-01')"))
    cfg = alembic_cfg(f"sqlite:///{tmp_path / 'old.db'}")
    command.stamp(cfg, "001_string_package_id")
    command.upgrade(cfg, "head")
    with eng.connect() as c:
        row = c.execute(sa.text("SELECT gallery_url, s3_key, size_bytes FROM deliverables")).one()
        assert tuple(row) == ("https://g.example/1", None, None)
        assert c.execute(sa.text("SELECT idempotency_key FROM bookings")).scalar() is None


def test_triggers_enforce_append_only_after_migration(tmp_path, alembic_cfg):
    eng = _old_db(tmp_path / "old.db")
    cfg = alembic_cfg(f"sqlite:///{tmp_path / 'old.db'}")
    command.stamp(cfg, "001_string_package_id")
    command.upgrade(cfg, "head")
    with eng.begin() as c:
        c.execute(sa.text("INSERT INTO users (id, clerk_id, email, name, role, created_at, updated_at) "
                          "VALUES ('u1','c','a@b.c','n','client','2026-01-01','2026-01-01')"))
        c.execute(sa.text("INSERT INTO bookings (id, client_id, shoot_type, package_id, start_time, end_time, location, "
                          "status, quote_total, deposit_amount, balance_paid, created_at, updated_at) VALUES "
                          "('b1','u1','h','p','2026-11-20','2026-11-20','x','pending_confirmation',0,0,0,'2026-01-01','2026-01-01')"))
        c.execute(sa.text("INSERT INTO booking_events (id, booking_id, event_type, created_at) VALUES ('e1','b1','x','2026-01-01')"))
    for sql in ("UPDATE booking_events SET event_type='y'", "DELETE FROM booking_events"):
        with pytest.raises(Exception, match="append-only"):
            with eng.begin() as c:
                c.execute(sa.text(sql))


def test_downgrade_removes_additions_and_keeps_s3_only_rows(tmp_path, alembic_cfg):
    eng = _old_db(tmp_path / "old.db")
    cfg = alembic_cfg(f"sqlite:///{tmp_path / 'old.db'}")
    command.stamp(cfg, "001_string_package_id")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "001_string_package_id")
    schema = _schema(eng)
    for table, cols in NEW_COLUMNS.items():
        assert not cols & set(schema[table][0]), table
    for table, names in NEW_INDEXES.items():
        assert not names & set(schema[table][1]), table
    assert schema["deliverables"][0]["gallery_url"] is False  # NOT NULL again (no null rows)
    assert _trigger_names(eng) == set()

    # With an S3-only row (NULL gallery_url) the column must stay nullable
    command.upgrade(cfg, "head")
    with eng.begin() as c:
        c.execute(sa.text("INSERT INTO users (id, clerk_id, email, name, role, created_at, updated_at) "
                          "VALUES ('u1','c','a@b.c','n','client','2026-01-01','2026-01-01')"))
        c.execute(sa.text("INSERT INTO bookings (id, client_id, shoot_type, package_id, start_time, end_time, location, "
                          "status, quote_total, deposit_amount, balance_paid, created_at, updated_at) VALUES "
                          "('b1','u1','h','p','2026-11-20','2026-11-20','x','pending_confirmation',0,0,0,'2026-01-01','2026-01-01')"))
        c.execute(sa.text("INSERT INTO deliverables (id, booking_id, s3_key, delivered_at) VALUES ('d1','b1','deliverables/x','2026-01-01')"))
    command.downgrade(cfg, "001_string_package_id")
    assert _schema(eng)["deliverables"][0]["gallery_url"] is True


def test_revision_chain():
    from alembic.script import ScriptDirectory

    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_current_head() == "002_resume_truth_coding"
    assert script.get_revision("002_resume_truth_coding").down_revision == "001_string_package_id"
