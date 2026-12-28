"""Availability: DB bookings as busy time, Google fail-open, business hours, cache."""

from datetime import datetime

import pytest
from sqlmodel import select

from app.models.booking import BookingStatus
from app.models.settings import Setting
from app.services import cache
from app.services.calendar import CalendarService

DAY = "from=2026-11-20&to=2026-11-20"  # Friday


def _slots(client, query=DAY):
    resp = client.get(f"/api/v1/availability?{query}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _busy_hours(slots):
    # Pacific wall-clock hour of each unavailable slot
    return [int(s["start"][11:13]) for s in slots if not s["available"]]


def test_db_booking_blocks_overlapping_slots(client, db_booking):
    # 18:00-19:30Z = 10:00-11:30 PST -> the 10:00 and 11:00 slots
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:30:00")
    slots = _slots(client)
    assert len(slots) == 10
    assert _busy_hours(slots) == [10, 11]


def test_adjacent_booking_does_not_block_neighbor_slot(client, db_booking):
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert _busy_hours(_slots(client)) == [10]


@pytest.mark.parametrize("status,blocks", [
    (BookingStatus.pending_confirmation, True), (BookingStatus.confirmed, True),
    (BookingStatus.deposit_paid, True), (BookingStatus.completed, True),
    (BookingStatus.cancelled, False), (BookingStatus.archived, False),
])
def test_only_blocking_statuses_are_busy(client, db_booking, status, blocks):
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", status=status)
    assert (_busy_hours(_slots(client)) == [10]) is blocks


def test_deleted_bookings_are_not_busy(client, db_booking):
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00", deleted_at=datetime(2026, 11, 1))
    assert _busy_hours(_slots(client)) == []


def test_booking_outside_hours_or_other_day_is_ignored(client, db_booking):
    db_booking("2026-11-20T06:00:00", "2026-11-20T07:00:00")  # 22:00-23:00 PST on the 19th
    db_booking("2026-11-21T18:00:00", "2026-11-21T19:00:00")
    assert _busy_hours(_slots(client)) == []


def test_google_busy_and_db_busy_combine(client, db_booking, google):
    google.busy = [{"start": "2026-11-20T21:00:00Z", "end": "2026-11-20T22:00:00Z"}]  # 13:00 PST
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert _busy_hours(_slots(client)) == [10, 13]


def test_google_failure_fails_open_but_db_still_blocks(client, db_booking, google):
    google.fail = True
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    slots = _slots(client)
    assert len(slots) == 10 and _busy_hours(slots) == [10]


def test_no_availability_invented_outside_business_hours(client):
    assert _slots(client, "from=2026-11-22&to=2026-11-22") == []  # Sunday closed
    slots = _slots(client)
    assert slots[0]["start"].startswith("2026-11-20T09:00") and slots[-1]["end"].startswith("2026-11-20T19:00")


# ── range validation ─────────────────────────────────────────────────────────

def test_availability_range_validation(client):
    assert client.get("/api/v1/availability?from=2026-11-20&to=2026-11-19").status_code == 422
    assert client.get("/api/v1/availability?from=2026-11-01&to=2026-12-01").status_code == 200  # 31 days
    assert client.get("/api/v1/availability?from=2026-11-01&to=2026-12-02").status_code == 422  # 32 days
    assert client.get("/api/v1/availability?from=2026-11-20&to=2026-11-20").status_code == 200


# ── cache invalidation ───────────────────────────────────────────────────────

def test_availability_is_cached_until_invalidated(client, db_booking):
    assert _busy_hours(_slots(client)) == []
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert _busy_hours(_slots(client)) == []  # stale on purpose: served from cache
    cache.delete_prefix("availability:")
    assert _busy_hours(_slots(client)) == [10]


def test_admin_status_change_and_cancel_invalidate_cache(client, db_booking, as_admin):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    assert _busy_hours(_slots(client)) == [10]
    assert client.patch(f"/api/v1/admin/bookings/{booking.id}", json={"status": "cancelled"}).status_code == 200
    assert _busy_hours(_slots(client)) == []

    other = db_booking("2026-11-20T20:00:00", "2026-11-20T21:00:00")
    cache.delete_prefix("availability:")  # direct DB insert bypasses the API's invalidation
    assert _busy_hours(_slots(client)) == [12]
    assert client.request("DELETE", f"/api/v1/admin/bookings/{other.id}").status_code == 204
    assert _busy_hours(_slots(client)) == []


def test_calendar_callback_invalidates_cache(client, db_booking, monkeypatch):
    _slots(client)
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    monkeypatch.setattr(CalendarService, "exchange_code", lambda self, code: None)
    monkeypatch.setattr(CalendarService, "consume_oauth_state", lambda self, state: state == "good")
    resp = client.get("/api/v1/admin/settings/google-calendar/callback?code=abc&state=good", follow_redirects=False)
    assert resp.status_code == 302 and "calendar=connected" in resp.headers["location"]
    assert _busy_hours(_slots(client)) == [10]


def test_calendar_connect_invalidates_cache(client, db_booking, as_admin, monkeypatch):
    _slots(client)
    db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    monkeypatch.setattr(CalendarService, "get_auth_url", lambda self, login_hint=None: "https://accounts.example/auth")
    assert client.post("/api/v1/admin/settings/google-calendar/connect").json() == {"auth_url": "https://accounts.example/auth"}
    assert _busy_hours(_slots(client)) == [10]


# ── business hours ───────────────────────────────────────────────────────────

def _hours(**overrides):
    days = [{"day": i, "open": "09:00", "close": "19:00", "enabled": 1 <= i <= 6} for i in range(7)]
    for day, change in overrides.items():
        days[int(day[1:])].update(change)
    return days


def test_settings_roundtrip_default_shape(client, as_admin):
    body = client.get("/api/v1/admin/settings").json()
    assert body["business_hours"] == _hours()


def test_patch_business_hours_changes_availability(client, as_admin):
    assert _slots(client, "from=2026-11-22&to=2026-11-22") == []  # Sunday closed (and now cached)
    resp = client.patch("/api/v1/admin/settings", json={"business_hours": _hours(
        d0={"enabled": True, "open": "10:00", "close": "12:00"},  # Sunday
        d5={"enabled": False},                                      # Friday closed
        d1={"open": "08:00", "close": "10:00"},                     # Monday short
    )})
    assert resp.status_code == 200
    assert resp.json()["business_hours"][0] == {"day": 0, "open": "10:00", "close": "12:00", "enabled": True}

    sunday = _slots(client, "from=2026-11-22&to=2026-11-22")  # cache was invalidated by the PATCH
    assert [s["start"][11:16] for s in sunday] == ["10:00", "11:00"]
    assert _slots(client) == []  # Friday
    monday = _slots(client, "from=2026-11-23&to=2026-11-23")
    assert [s["start"][11:16] for s in monday] == ["08:00", "09:00"]


def test_non_hour_boundaries_only_yield_slots_that_fit(client, as_admin):
    client.patch("/api/v1/admin/settings", json={"business_hours": _hours(d5={"open": "09:30", "close": "12:00"})})
    assert [s["start"][11:16] for s in _slots(client)] == ["09:30", "10:30"]


def test_all_days_disabled_means_no_availability(client, as_admin):
    client.patch("/api/v1/admin/settings", json={"business_hours": _hours(**{f"d{i}": {"enabled": False} for i in range(7)})})
    assert _slots(client, "from=2026-11-16&to=2026-11-22") == []


@pytest.mark.parametrize("bad", [
    [{"day": 7, "open": "09:00", "close": "10:00", "enabled": True}],
    [{"day": -1, "open": "09:00", "close": "10:00", "enabled": True}],
    [{"day": 1, "open": "9am", "close": "10:00", "enabled": True}],
    [{"day": 1, "open": "09:00", "close": "25:00", "enabled": True}],
    [{"day": 1, "open": "10:00", "close": "09:00", "enabled": True}],
    [{"day": 1, "open": "09:00", "close": "09:00", "enabled": True}],
    [{"day": 1, "open": "09:00", "close": "10:00"}],
    [{"day": 1, "open": "09:00", "close": "10:00", "enabled": True}] * 2,
    ["monday"],
])
def test_invalid_business_hours_rejected(client, as_admin, session, bad):
    assert client.patch("/api/v1/admin/settings", json={"business_hours": bad}).status_code == 422
    assert session.exec(select(Setting).where(Setting.key == "business_hours_ui")).first() is None


def test_disabled_day_with_inverted_times_is_allowed(client, as_admin):
    resp = client.patch("/api/v1/admin/settings", json={"business_hours": [
        {"day": 2, "open": "18:00", "close": "09:00", "enabled": False}]})
    assert resp.status_code == 200


def test_generic_put_validates_and_invalidates(client, as_admin):
    _slots(client)
    bad = client.put("/api/v1/admin/settings/business_hours_ui", json={"value": [{"day": 99}]})
    assert bad.status_code == 422
    assert client.put("/api/v1/admin/settings/business_hours_ui", json={"value": None}).status_code == 422
    ok = client.put("/api/v1/admin/settings/business_hours_ui", json={"value": _hours(d5={"enabled": False})})
    assert ok.status_code == 200
    assert _slots(client) == []


def test_malformed_stored_hours_fall_back_instead_of_crashing(client, session):
    session.add(Setting(key="business_hours_ui", value="garbage"))
    session.commit()
    assert len(_slots(client)) == 10


def test_legacy_business_hours_still_honored(client, session):
    # Legacy shape: python weekday numbers, start/end hour
    session.add(Setting(key="business_hours", value={
        "timezone": "America/Los_Angeles", "days": [4], "start_hour": 12, "end_hour": 14}))
    session.commit()
    assert [s["start"][11:16] for s in _slots(client)] == ["12:00", "13:00"]  # Friday only
    assert _slots(client, "from=2026-11-23&to=2026-11-23") == []             # Monday closed


def test_legacy_hours_are_shown_in_ui_shape(client, as_admin, session):
    session.add(Setting(key="business_hours", value={"days": [4], "start_hour": 12, "end_hour": 14}))
    session.commit()
    shown = client.get("/api/v1/admin/settings").json()["business_hours"]
    friday = next(d for d in shown if d["day"] == 5)
    assert friday == {"day": 5, "open": "12:00", "close": "14:00", "enabled": True}
    assert [d["enabled"] for d in shown] == [False] * 5 + [True, False]


def test_ui_hours_win_over_legacy(client, as_admin, session):
    session.add(Setting(key="business_hours", value={"days": [4], "start_hour": 12, "end_hour": 14}))
    session.commit()
    client.patch("/api/v1/admin/settings", json={"business_hours": _hours(d5={"open": "15:00", "close": "16:00"})})
    assert [s["start"][11:16] for s in _slots(client)] == ["15:00"]
