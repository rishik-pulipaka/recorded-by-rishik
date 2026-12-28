"""Emails, group pricing, cancellation notices and calendar connect security."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
import resend

from app.config import settings
from app.models.settings import Setting
from app.services.calendar import CalendarService
from app.services.email import EmailService

CALLBACK = "/api/v1/admin/settings/google-calendar/callback"


@pytest.fixture()
def outbox(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(settings, "RESEND_API_KEY", "test")
    monkeypatch.setattr(resend.Emails, "send", lambda msg: sent.append(msg))
    return sent


def _group(booking_payload, **kw):
    return booking_payload(**{
        "shoot_type": "group_headshots", "package_id": "group-headshot-sm",
        "end_time": "2026-11-20T11:00:00", **kw,
    })


# ── emails ───────────────────────────────────────────────────────────────────

def test_emails_show_pacific_time_and_escape_input(client, pricing, booking_payload, outbox):
    body = booking_payload(name="<b>Eve</b>", special_notes="<script>x</script>")
    assert client.post("/api/v1/bookings", json=body).status_code == 201
    admin, guest = outbox
    for mail in (admin, guest):
        assert "Friday, November 20, 2026 at 10:00 AM Pacific Time" in mail["html"]
        assert "<b>Eve</b>" not in mail["html"] and "<script>" not in mail["html"]
    assert admin["reply_to"] == body["email"]
    assert guest["to"] == [body["email"]] and guest["reply_to"] == "recordedbyrishik@gmail.com"


def test_summer_times_use_daylight_time():
    from app.services.email import _when
    assert _when(datetime(2026, 7, 16, 16, 0)) == "Thursday, July 16, 2026 at 9:00 AM Pacific Time"


def test_no_email_promises_a_reminder(outbox):
    booking = SimpleNamespace(start_time=datetime(2026, 7, 16, 16), location="x", shoot_type="h", quote_total=1)
    EmailService().send_booking_confirmed_client(booking, SimpleNamespace(name="A", email="a@b.co"))
    assert "reminder" not in outbox[0]["html"].lower()


def test_client_email_failure_still_notifies_admin_and_uses_saved_address(
    client, session, pricing, booking_payload, monkeypatch
):
    session.add(Setting(key="notification_email", value="me@example.com"))
    session.commit()
    got = []

    def send(msg):
        if msg["to"] != ["me@example.com"]:
            raise RuntimeError("403 sandbox")
        got.append(msg)

    monkeypatch.setattr(settings, "RESEND_API_KEY", "test")
    monkeypatch.setattr(resend.Emails, "send", send)
    assert client.post("/api/v1/bookings", json=booking_payload()).status_code == 201
    assert len(got) == 1


def test_contact_form_reports_failure(client, monkeypatch):
    msg = {"name": "A", "email": "a@example.com", "subject": "Hello", "message": "Hello there friend"}
    assert client.post("/api/v1/contact", json=msg).status_code == 204

    def boom(self, payload):
        raise RuntimeError("down")

    monkeypatch.setattr(EmailService, "send_contact_form", boom)
    assert client.post("/api/v1/contact", json=msg).status_code == 502


@pytest.mark.parametrize("how", ["delete", "patch"])
def test_cancelling_tells_the_client(client, db_booking, as_admin, outbox, how):
    booking = db_booking("2026-11-20T18:00:00", "2026-11-20T19:00:00")
    url = f"/api/v1/admin/bookings/{booking.id}"
    resp = client.delete(url) if how == "delete" else client.patch(url, json={"status": "cancelled"})
    assert resp.status_code in (200, 204)
    assert ["cancelled" in m["subject"].lower() for m in outbox] == [True]


# ── group pricing ────────────────────────────────────────────────────────────

def test_group_booking_charges_every_person(client, pricing, booking_payload):
    quote = client.post("/api/v1/quotes", json={
        "session_id": "s", "shoot_type": "group_headshots", "package_id": "group-headshot-sm",
        "addon_ids": ["rush"], "date": "2026-11-20", "location": "x", "group_size": 4,
    }).json()
    assert Decimal(quote["total"]) == Decimal("270.00")  # 4 x 55 + 50, add-on charged once
    resp = client.post("/api/v1/bookings", json=_group(
        booking_payload, group_size=4, addon_ids=["rush"], quote_id=quote["id"]))
    assert resp.status_code == 201
    assert Decimal(resp.json()["quote_total"]) == Decimal("270.00") and resp.json()["group_size"] == 4


@pytest.mark.parametrize("size", [None, 1, 5])
def test_group_size_is_required_and_in_range(client, pricing, booking_payload, size):
    assert client.post("/api/v1/bookings", json=_group(booking_payload, group_size=size)).status_code == 422


def test_quote_for_fewer_people_cannot_be_used(client, pricing, booking_payload):
    quote = client.post("/api/v1/quotes", json={
        "session_id": "s", "shoot_type": "group_headshots", "package_id": "group-headshot-sm",
        "addon_ids": [], "date": "2026-11-20", "location": "x", "group_size": 2,
    }).json()
    resp = client.post("/api/v1/bookings", json=_group(booking_payload, group_size=4, quote_id=quote["id"]))
    assert resp.status_code == 422


def test_group_size_is_ignored_for_solo_packages(client, pricing, booking_payload):
    resp = client.post("/api/v1/bookings", json=booking_payload(group_size=9))
    assert Decimal(resp.json()["quote_total"]) == Decimal("65.00") and resp.json()["group_size"] is None


# ── calendar connect ─────────────────────────────────────────────────────────

def test_calendar_callback_needs_the_admins_one_time_state(client, session, as_admin, monkeypatch):
    linked = []
    monkeypatch.setattr(CalendarService, "exchange_code", lambda self, code: linked.append(code))
    monkeypatch.setattr(CalendarService, "_build_flow", lambda self: SimpleNamespace(
        authorization_url=lambda **kw: (f"https://g.example/?state={kw['state']}", kw["state"])))

    def hit(query):
        return client.get(f"{CALLBACK}?{query}", follow_redirects=False).headers["location"]

    assert "calendar=error" in hit("code=evil")
    state = client.post("/api/v1/admin/settings/google-calendar/connect").json()["auth_url"].split("state=")[1]
    assert "calendar=error" in hit("code=evil&state=wrong")
    assert "calendar=connected" in hit(f"code=mine&state={state}")
    assert "calendar=error" in hit(f"code=again&state={state}")
    assert linked == ["mine"]


# ── sports and weekends ──────────────────────────────────────────────────────

def test_sports_games_are_flat_priced_and_weekends_cost_the_same(client, pricing):
    def total(shoot, package, day):
        return Decimal(client.post("/api/v1/quotes", json={
            "session_id": "s", "shoot_type": shoot, "package_id": package,
            "addon_ids": [], "date": day, "location": "x",
        }).json()["total"])

    assert total("sports", "sports-standard", "2026-11-21") == Decimal("150.00")  # Saturday
    assert total("team_sports", "team-game", "2026-11-20") == Decimal("300.00")
