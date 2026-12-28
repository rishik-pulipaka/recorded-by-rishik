"""Booking lifecycle: transitions, audit events, append-only log, analytics."""

import itertools
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlmodel import select

from app.models.booking import AppendOnlyViolation, BookingEvent, BookingStatus
from app.models.quote import Quote
from app.services import cache, scheduling
from app.services.email import EmailService

S = BookingStatus
ALLOWED = {
    (S.pending_confirmation, S.confirmed), (S.pending_confirmation, S.cancelled), (S.pending_confirmation, S.archived),
    (S.confirmed, S.deposit_paid), (S.confirmed, S.cancelled), (S.confirmed, S.archived),
    (S.deposit_paid, S.completed), (S.deposit_paid, S.cancelled), (S.deposit_paid, S.archived),
    (S.completed, S.archived),
}


def _events(session, booking):
    return session.exec(
        select(BookingEvent).where(BookingEvent.booking_id == booking.id).order_by(BookingEvent.created_at)
    ).all()


def _patch(client, booking, **body):
    return client.patch(f"/api/v1/admin/bookings/{booking.id}", json=body)


@pytest.fixture(autouse=True)
def _quiet_email(monkeypatch):
    monkeypatch.setattr(EmailService, "send_booking_confirmed_client", lambda self, b, c: None)


# ── transitions ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("old,new", list(itertools.product(S, S)))
def test_transition_matrix(client, session, as_admin, db_booking, old, new):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", status=old)
    resp = _patch(client, booking, status=new.value)
    events = _events(session, booking)
    session.refresh(booking)
    if old == new:
        assert resp.status_code == 200 and booking.status == old and events == []
    elif (old, new) in ALLOWED:
        assert resp.status_code == 200 and booking.status == new
        assert [e.event_type for e in events] == ["status_changed"]
        assert events[0].payload == {"from": old.value, "to": new.value}
        assert events[0].created_by == as_admin.id
    else:
        assert resp.status_code == 409, (old, new)
        assert booking.status == old and events == []


def test_transition_table_matches_spec():
    allowed = {(o, n) for o in S for n in scheduling.ALLOWED_TRANSITIONS[o]}
    assert allowed == ALLOWED
    assert scheduling.ALLOWED_TRANSITIONS[S.archived] == frozenset() == scheduling.ALLOWED_TRANSITIONS[S.cancelled]


def test_invalid_transition_applies_no_partial_updates(client, session, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", status=S.archived)
    resp = _patch(client, booking, status="confirmed", internal_notes="sneaky", deposit_amount="50", balance_paid=True)
    assert resp.status_code == 409
    session.refresh(booking)
    assert booking.internal_notes is None and booking.deposit_amount == 0 and booking.balance_paid is False
    assert _events(session, booking) == []


def test_unknown_or_deleted_booking_404(client, as_admin, db_booking):
    assert client.patch(f"/api/v1/admin/bookings/{uuid.uuid4()}", json={}).status_code == 404
    gone = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", deleted_at=datetime(2026, 11, 1))
    assert _patch(client, gone, internal_notes="x").status_code == 404


# ── audit of non-status edits ────────────────────────────────────────────────

def test_deposit_balance_and_notes_edits_are_audited(client, session, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    resp = _patch(client, booking, deposit_amount="40.5", balance_paid=True, internal_notes="Secret client detail")
    assert resp.status_code == 200
    (event,) = _events(session, booking)
    assert event.event_type == "booking_updated"
    assert event.payload["fields"] == ["balance_paid", "deposit_amount", "internal_notes"]
    assert event.payload["deposit_amount"] == {"from": "0.00", "to": "40.50"}
    assert event.payload["balance_paid"] == {"from": False, "to": True}
    assert "Secret client detail" not in str(event.payload)  # field name only
    session.refresh(booking)
    assert booking.deposit_amount == Decimal("40.50") and booking.balance_paid is True


def test_status_plus_field_edit_writes_both_events(client, session, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    _patch(client, booking, status="confirmed", deposit_amount="25")
    assert [e.event_type for e in _events(session, booking)] == ["status_changed", "booking_updated"]


def test_noop_update_writes_no_event(client, session, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", internal_notes="same", deposit_amount=Decimal("10"))
    assert _patch(client, booking, internal_notes="same", deposit_amount="10.00", balance_paid=False).status_code == 200
    assert _patch(client, booking).status_code == 200
    assert _events(session, booking) == []


def test_negative_deposit_rejected(client, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert _patch(client, booking, deposit_amount="-1").status_code == 422


# ── confirmation conflict + side effects ─────────────────────────────────────

def test_confirming_overlapping_legacy_pending_is_409_without_partial_update(client, session, as_admin, db_booking):
    a = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    b = db_booking("2026-11-20T18:30:00", "2026-11-20T19:30:00")  # legacy overlap
    resp = _patch(client, b, status="confirmed", internal_notes="should not stick")
    assert resp.status_code == 409
    session.refresh(b)
    assert b.status == S.pending_confirmation and b.internal_notes is None
    assert _events(session, b) == []
    # Once the other booking is cancelled the confirmation goes through
    assert _patch(client, a, status="cancelled").status_code == 200
    assert _patch(client, b, status="confirmed").status_code == 200


def test_confirming_ignores_itself_and_adjacent_bookings(client, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    db_booking("2026-11-20T19:00:00", "2026-11-20T20:00:00")
    db_booking("2026-11-20T16:00:00", "2026-11-20T17:00:00", status=S.cancelled)
    assert _patch(client, booking, status="confirmed").status_code == 200


def test_confirm_creates_calendar_event_and_persists_id(client, session, as_admin, db_booking, google):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    resp = _patch(client, booking, status="confirmed")
    assert resp.status_code == 200 and resp.json()["calendar_event_id"] == "evt-1"
    session.refresh(booking)
    assert booking.calendar_event_id == "evt-1"
    assert [e.event_type for e in _events(session, booking)] == ["status_changed", "calendar_event_created"]
    assert google.inserted[0]["start"]["dateTime"].startswith("2026-11-20T18:00:00")
    assert "Package: headshot-basic" in google.inserted[0]["description"]


def test_calendar_event_creation_is_idempotent_and_audited(session, db_booking, google):
    from app.models.user import User
    from app.services.calendar import CalendarService

    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    owner = session.get(User, booking.client_id)
    assert CalendarService(session).create_booking_event(booking, owner) == "evt-1"
    # a second call must not insert another Google event or another audit row
    assert CalendarService(session).create_booking_event(booking, owner) == "evt-1"
    assert len(google.inserted) == 1
    assert [e.event_type for e in _events(session, booking)] == ["calendar_event_created"]


def test_calendar_not_connected_is_a_noop(session, db_booking):
    from app.models.user import User
    from app.services.calendar import CalendarService

    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert CalendarService(session).create_booking_event(booking, session.get(User, booking.client_id)) is None
    assert _events(session, booking) == []


def test_failed_calendar_persist_rolls_back_and_removes_google_event(session, db_booking, google, monkeypatch):
    from app.models.user import User
    from app.services.calendar import CalendarService

    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    owner = session.get(User, booking.client_id)
    monkeypatch.setattr(session, "commit", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        CalendarService(session).create_booking_event(booking, owner)
    assert google.deleted == ["evt-1"]  # no orphaned Google event


def test_email_and_calendar_failures_never_roll_back_confirmation(client, session, as_admin, db_booking, google, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(EmailService, "send_booking_confirmed_client", boom)
    google.events = boom
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    resp = _patch(client, booking, status="confirmed")
    assert resp.status_code == 200 and resp.json()["status"] == "confirmed"
    session.refresh(booking)
    assert booking.status == S.confirmed and booking.calendar_event_id is None
    assert [e.event_type for e in _events(session, booking)] == ["status_changed"]


def test_calendar_failure_does_not_block_email(client, db_booking, as_admin, google, monkeypatch):
    sent = []
    monkeypatch.setattr(EmailService, "send_booking_confirmed_client", lambda self, b, c: sent.append(b.id))
    google.events = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert _patch(client, booking, status="confirmed").status_code == 200
    assert sent == [booking.id]


def test_cancel_via_patch_deletes_calendar_event(client, as_admin, db_booking, google):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", status=S.confirmed, calendar_event_id="evt-9")
    assert _patch(client, booking, status="cancelled").status_code == 200
    assert google.deleted == ["evt-9"]


# ── DELETE (cancel) ──────────────────────────────────────────────────────────

def test_delete_cancels_audits_and_releases_calendar(client, session, as_admin, db_booking, google):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", status=S.confirmed, calendar_event_id="evt-7")
    cache.set_json("availability:2026-11-20:2026-11-20", ["stale"], 60)
    resp = client.request("DELETE", f"/api/v1/admin/bookings/{booking.id}")
    assert resp.status_code == 204
    session.refresh(booking)
    assert booking.status == S.cancelled and booking.deleted_at is not None
    (event,) = _events(session, booking)
    assert event.event_type == "booking_cancelled" and event.payload == {"from": "confirmed"}
    assert google.deleted == ["evt-7"]
    assert cache.get_json("availability:2026-11-20:2026-11-20") is None


def test_delete_twice_is_404_and_cancelled_is_409(client, session, as_admin, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert client.request("DELETE", f"/api/v1/admin/bookings/{booking.id}").status_code == 204
    assert client.request("DELETE", f"/api/v1/admin/bookings/{booking.id}").status_code == 404
    assert client.request("DELETE", f"/api/v1/admin/bookings/{uuid.uuid4()}").status_code == 404
    assert len(_events(session, booking)) == 1

    already = db_booking("2026-11-21T18:00:00", "2026-11-21T19:00:00", status=S.cancelled)
    assert client.request("DELETE", f"/api/v1/admin/bookings/{already.id}").status_code == 409


@pytest.mark.parametrize("status", [S.completed, S.archived])
def test_delete_follows_transition_rules(client, session, as_admin, db_booking, status):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", status=status)
    assert client.request("DELETE", f"/api/v1/admin/bookings/{booking.id}").status_code == 409
    session.refresh(booking)
    assert booking.status == status and booking.deleted_at is None and _events(session, booking) == []


# ── append-only audit log ────────────────────────────────────────────────────

def _event(session, db_booking):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    event = BookingEvent(booking_id=booking.id, event_type="x", payload={"a": 1})
    session.add(event)
    session.commit()
    return event


def test_orm_update_is_rejected(session, db_booking):
    event = _event(session, db_booking)
    event.event_type = "tampered"
    with pytest.raises(AppendOnlyViolation):
        session.commit()
    session.rollback()
    assert session.get(BookingEvent, event.id).event_type == "x"


def test_orm_delete_is_rejected(session, db_booking):
    event = _event(session, db_booking)
    session.delete(event)
    with pytest.raises(AppendOnlyViolation):
        session.commit()
    session.rollback()
    assert session.get(BookingEvent, event.id) is not None


def test_sqlite_triggers_block_raw_update_and_delete(engine, db_booking, session):
    from app.db_triggers import install_booking_event_triggers

    event = _event(session, db_booking)
    with engine.begin() as conn:
        install_booking_event_triggers(conn)
        install_booking_event_triggers(conn)  # idempotent
    for sql in ("UPDATE booking_events SET event_type='t'", "DELETE FROM booking_events"):
        with pytest.raises(Exception, match="append-only"):
            with engine.begin() as conn:
                conn.execute(text(sql))
    session.expire_all()
    assert session.get(BookingEvent, event.id).event_type == "x"
    # inserts are still fine
    session.add(BookingEvent(booking_id=event.booking_id, event_type="y"))
    session.commit()


def test_tables_can_still_be_dropped_with_triggers(engine, db_booking, session):
    from sqlmodel import SQLModel

    from app.db_triggers import install_booking_event_triggers

    _event(session, db_booking)
    session.close()
    with engine.begin() as conn:
        install_booking_event_triggers(conn)
    SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)  # fixture teardown drops again


# ── analytics ────────────────────────────────────────────────────────────────

def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def test_upcoming_window_is_now_to_seven_days_and_excludes_dead_bookings(client, as_admin, db_booking):
    now = _now()
    hour = timedelta(hours=1)

    def at(delta, **kw):
        start = (now + delta).replace(tzinfo=None)
        return db_booking(start, start + hour, **kw)

    at(timedelta(hours=2))                                # in
    at(timedelta(days=3), status=S.confirmed)             # in
    at(timedelta(days=6, hours=23), status=S.completed)   # in (completed still counts as scheduled)
    at(timedelta(days=7, hours=1))                        # out: beyond window
    at(timedelta(hours=-3))                               # out: already started
    at(timedelta(days=1), status=S.cancelled)             # out
    at(timedelta(days=1), status=S.archived)              # out
    at(timedelta(days=2), deleted_at=datetime(2026, 1, 1))  # out
    body = client.get("/api/v1/admin/analytics/overview").json()
    assert body["upcoming_shoots_7d"] == 3


def test_pending_count_excludes_deleted(client, as_admin, db_booking):
    db_booking("2030-01-01T10:00:00", "2030-01-01T11:00:00")
    db_booking("2030-01-02T10:00:00", "2030-01-02T11:00:00", deleted_at=datetime(2026, 1, 1))
    db_booking("2030-01-03T10:00:00", "2030-01-03T11:00:00", status=S.confirmed)
    assert client.get("/api/v1/admin/analytics/overview").json()["pending_confirmations"] == 1


def test_month_revenue_uses_pacific_month_bounds(client, as_admin, db_booking):
    local = _now().astimezone(scheduling.BUSINESS_TZ)
    month_start = scheduling.to_db(local.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
    next_month = scheduling.to_db((local.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=32)).replace(day=1))
    hour = timedelta(hours=1)

    def book(start, total, status=S.confirmed, **kw):
        return db_booking(start, start + hour, status=status, quote_total=Decimal(total), **kw)

    book(month_start + timedelta(hours=1), "100")                    # in
    book(month_start, "50.5", status=S.completed)                    # in (boundary inclusive)
    book(month_start - timedelta(minutes=1), "1000")                 # previous month Pacific
    book(next_month, "2000")                                         # next month
    book(month_start + timedelta(days=1), "300", status=S.pending_confirmation)
    book(month_start + timedelta(days=1), "400", status=S.cancelled)
    book(month_start + timedelta(days=2), "500", deleted_at=datetime(2026, 1, 1))
    assert client.get("/api/v1/admin/analytics/overview").json()["revenue_this_month"] == 150.5


def test_funnel_counts_conversions(client, session, as_admin, pricing, db_booking):
    for i in range(3):
        session.add(Quote(session_id=f"s{i}", shoot_type="headshots", total=Decimal("65"),
                          valid_until=_now() + timedelta(hours=1)))
    converted = session.exec(select(Quote)).first()
    converted.converted_to_booking_id = db_booking("2030-01-01T10:00:00", "2030-01-01T11:00:00", status=S.confirmed).id
    session.add(converted)
    session.commit()
    funnel = client.get("/api/v1/admin/analytics/funnel").json()
    assert funnel == {"quotes_started": 3, "quotes_converted": 1, "bookings_confirmed": 1, "conversion_rate": 33.3}
