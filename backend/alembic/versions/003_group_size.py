"""group size on quotes and bookings, for per-person packages

Revision ID: 003_group_size
Revises: 002_resume_truth_coding

Adds nullable columns only. Skips a column that already exists, so it is safe
on a database where create_all() built the tables first.
"""
import sqlalchemy as sa
from alembic import op

revision = "003_group_size"
down_revision = "002_resume_truth_coding"
branch_labels = None
depends_on = None

TABLES = ("quotes", "bookings")


def _has_column(table: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and any(c["name"] == "group_size" for c in insp.get_columns(table))


def upgrade() -> None:
    for table in TABLES:
        if sa.inspect(op.get_bind()).has_table(table) and not _has_column(table):
            op.add_column(table, sa.Column("group_size", sa.Integer(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        if _has_column(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column("group_size")
