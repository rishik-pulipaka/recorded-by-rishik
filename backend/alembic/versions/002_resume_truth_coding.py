"""pricing slugs, booking idempotency, S3 deliverables, append-only audit log

Revision ID: 002_resume_truth_coding
Revises: 001_string_package_id
Create Date: 2026-12-21

Adds (each step is skipped when already present, so it is safe on an
existing database and on one where create_all() already built the tables):
  * pricing_rules.slug (unique index)
  * quotes.service_date
  * bookings.idempotency_key (unique index) + request_fingerprint
  * bookings.start_time / bookings.status indexes
  * deliverables: gallery_url nullable; s3_key (unique index),
    original_filename, content_type, size_bytes
  * booking_events append-only triggers (Postgres plpgsql, SQLite)

Fresh create_all() databases get the same columns/indexes from the models;
the triggers there are installed at app startup (app/db_triggers.py).
"""
import sqlalchemy as sa
from alembic import op

revision = "002_resume_truth_coding"
down_revision = "001_string_package_id"
branch_labels = None
depends_on = None


# ── helpers ──────────────────────────────────────────────────────────────────

def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _inspector().has_table(name)


def _columns(table: str) -> dict[str, dict]:
    return {c["name"]: c for c in _inspector().get_columns(table)}


def _index_names(table: str) -> set[str]:
    return {i["name"] for i in _inspector().get_indexes(table)}


def _add_column(table: str, column: sa.Column) -> None:
    if _has_table(table) and column.name not in _columns(table):
        op.add_column(table, column)


def _create_index(name: str, table: str, cols: list[str], unique: bool = False) -> None:
    if _has_table(table) and set(cols) <= set(_columns(table)) and name not in _index_names(table):
        op.create_index(name, table, cols, unique=unique)


def _drop_index(name: str, table: str) -> None:
    if _has_table(table) and name in _index_names(table):
        op.drop_index(name, table_name=table)


def _drop_column(table: str, column: str) -> None:
    if _has_table(table) and column in _columns(table):
        with op.batch_alter_table(table) as batch:
            batch.drop_column(column)


# ── triggers ─────────────────────────────────────────────────────────────────

_PG_FUNCTION = """
CREATE OR REPLACE FUNCTION booking_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'booking_events is append-only';
END;
$$ LANGUAGE plpgsql;
"""


def _install_triggers() -> None:
    bind = op.get_bind()
    if not _has_table("booking_events"):
        return
    if bind.dialect.name == "postgresql":
        op.execute(_PG_FUNCTION)
        op.execute("DROP TRIGGER IF EXISTS booking_events_append_only_trg ON booking_events")
        op.execute(
            "CREATE TRIGGER booking_events_append_only_trg "
            "BEFORE UPDATE OR DELETE ON booking_events "
            "FOR EACH ROW EXECUTE FUNCTION booking_events_append_only()"
        )
    elif bind.dialect.name == "sqlite":
        op.execute(
            "CREATE TRIGGER IF NOT EXISTS booking_events_no_update BEFORE UPDATE ON booking_events "
            "BEGIN SELECT RAISE(ABORT, 'booking_events is append-only'); END"
        )
        op.execute(
            "CREATE TRIGGER IF NOT EXISTS booking_events_no_delete BEFORE DELETE ON booking_events "
            "BEGIN SELECT RAISE(ABORT, 'booking_events is append-only'); END"
        )


def _drop_triggers() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        if _has_table("booking_events"):
            op.execute("DROP TRIGGER IF EXISTS booking_events_append_only_trg ON booking_events")
        op.execute("DROP FUNCTION IF EXISTS booking_events_append_only()")
    elif bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS booking_events_no_update")
        op.execute("DROP TRIGGER IF EXISTS booking_events_no_delete")


# ── migration ────────────────────────────────────────────────────────────────

def upgrade() -> None:
    # pricing catalog slugs
    _add_column("pricing_rules", sa.Column("slug", sa.String(), nullable=True))
    _create_index("ix_pricing_rules_slug", "pricing_rules", ["slug"], unique=True)

    # quotes: the date a quote was priced for (weekend modifier)
    _add_column("quotes", sa.Column("service_date", sa.Date(), nullable=True))

    # bookings: idempotency + query indexes
    _add_column("bookings", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    _add_column("bookings", sa.Column("request_fingerprint", sa.String(length=64), nullable=True))
    _create_index("ix_bookings_idempotency_key", "bookings", ["idempotency_key"], unique=True)
    _create_index("ix_bookings_start_time", "bookings", ["start_time"])
    _create_index("ix_bookings_status", "bookings", ["status"])

    # deliverables: S3-backed files; the gallery link becomes optional
    _add_column("deliverables", sa.Column("s3_key", sa.String(), nullable=True))
    _add_column("deliverables", sa.Column("original_filename", sa.String(), nullable=True))
    _add_column("deliverables", sa.Column("content_type", sa.String(), nullable=True))
    _add_column("deliverables", sa.Column("size_bytes", sa.BigInteger(), nullable=True))
    _create_index("ix_deliverables_s3_key", "deliverables", ["s3_key"], unique=True)
    if _has_table("deliverables") and not _columns("deliverables")["gallery_url"]["nullable"]:
        with op.batch_alter_table("deliverables") as batch:
            batch.alter_column("gallery_url", existing_type=sa.String(), nullable=True)

    _install_triggers()


def downgrade() -> None:
    _drop_triggers()

    _drop_index("ix_deliverables_s3_key", "deliverables")
    for col in ("size_bytes", "content_type", "original_filename", "s3_key"):
        _drop_column("deliverables", col)
    # gallery_url goes back to NOT NULL only if no S3-only rows would violate
    # it; otherwise it stays nullable (the data is more important than the
    # constraint).
    if _has_table("deliverables") and _columns("deliverables")["gallery_url"]["nullable"]:
        nulls = op.get_bind().execute(
            sa.text("SELECT COUNT(*) FROM deliverables WHERE gallery_url IS NULL")
        ).scalar()
        if not nulls:
            with op.batch_alter_table("deliverables") as batch:
                batch.alter_column("gallery_url", existing_type=sa.String(), nullable=False)

    _drop_index("ix_bookings_status", "bookings")
    _drop_index("ix_bookings_start_time", "bookings")
    _drop_index("ix_bookings_idempotency_key", "bookings")
    _drop_column("bookings", "request_fingerprint")
    _drop_column("bookings", "idempotency_key")

    _drop_column("quotes", "service_date")

    _drop_index("ix_pricing_rules_slug", "pricing_rules")
    _drop_column("pricing_rules", "slug")
