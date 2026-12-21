"""Booking schedule rules shared by the booking, admin and calendar code.

* Time normalization: client input that is naive is Pacific wall time (the
  business timezone); everything is converted to UTC. The database stores
  naive UTC datetimes, and naive values read back are treated as UTC.
* Conflict detection: a booking blocks its time range while it is in one of
  BLOCKING_STATUSES and not soft-deleted. Adjacent ranges (end == start) do
  not conflict.
* Lifecycle: the explicit allowed status transitions.
"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
import uuid
from sqlalchemy import text
from sqlmodel import Session, select
from app.models.booking import Booking, BookingStatus

BUSINESS_TZ = ZoneInfo("America/Los_Angeles")

BLOCKING_STATUSES = (
    BookingStatus.pending_confirmation,
    BookingStatus.confirmed,
    BookingStatus.deposit_paid,
    BookingStatus.completed,
)

ALLOWED_TRANSITIONS: dict[BookingStatus, frozenset[BookingStatus]] = {
    BookingStatus.pending_confirmation: frozenset({BookingStatus.confirmed, BookingStatus.cancelled, BookingStatus.archived}),
    BookingStatus.confirmed: frozenset({BookingStatus.deposit_paid, BookingStatus.cancelled, BookingStatus.archived}),
    BookingStatus.deposit_paid: frozenset({BookingStatus.completed, BookingStatus.cancelled, BookingStatus.archived}),
    BookingStatus.completed: frozenset({BookingStatus.archived}),
    BookingStatus.archived: frozenset(),
    BookingStatus.cancelled: frozenset(),
}

# Arbitrary constant: serializes the check-then-insert for the single
# photographer's calendar across API workers on Postgres.
_SCHEDULE_LOCK_KEY = 7_340_001


def can_transition(old: BookingStatus, new: BookingStatus) -> bool:
    return old == new or new in ALLOWED_TRANSITIONS[old]


def as_utc(dt: datetime) -> datetime:
    """Aware UTC. Naive input is assumed to already be UTC (DB values)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def client_input_to_utc(dt: datetime) -> datetime:
    """Aware UTC. Naive client input is Pacific wall time."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BUSINESS_TZ)
    return dt.astimezone(timezone.utc)


def to_db(dt: datetime) -> datetime:
    """Naive UTC, the representation stored in the database."""
    return as_utc(dt).replace(tzinfo=None)


def business_date(dt: datetime) -> date:
    """Calendar date of an instant in the business timezone."""
    return as_utc(dt).astimezone(BUSINESS_TZ).date()


def acquire_schedule_lock(session: Session) -> None:
    """Postgres: transaction-scoped advisory lock (released on commit/rollback).

    Held before the conflict check so two concurrent requests for the same
    slot cannot both pass it. A no-op elsewhere (SQLite tests are sequential).
    """
    bind = session.get_bind()
    if bind.dialect.name == "postgresql":
        session.connection().execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _SCHEDULE_LOCK_KEY})


def find_conflict(
    session: Session,
    start: datetime,
    end: datetime,
    exclude_booking_id: uuid.UUID | None = None,
) -> Booking | None:
    q = select(Booking).where(
        Booking.status.in_(BLOCKING_STATUSES),  # type: ignore[attr-defined]
        Booking.deleted_at == None,  # noqa: E711
        Booking.start_time < to_db(end),
        Booking.end_time > to_db(start),
    )
    if exclude_booking_id is not None:
        q = q.where(Booking.id != exclude_booking_id)
    return session.exec(q.order_by(Booking.start_time)).first()


def blocking_intervals(session: Session, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Aware-UTC (start, end) of blocking bookings overlapping [start, end)."""
    rows = session.exec(
        select(Booking.start_time, Booking.end_time).where(
            Booking.status.in_(BLOCKING_STATUSES),  # type: ignore[attr-defined]
            Booking.deleted_at == None,  # noqa: E711
            Booking.start_time < to_db(end),
            Booking.end_time > to_db(start),
        )
    ).all()
    return [(as_utc(s), as_utc(e)) for s, e in rows]
