"""POST /bookings: DB pricing, snapshots, quote conversion, conflicts, idempotency."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.models.booking import Booking, BookingAddon, BookingEvent, BookingStatus
from app.models.quote import Quote
from app.models.user import User
from app.routers import public
from app.services.email import EmailService


def _post(client, payload, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post("/api/v1/bookings", json=payload, headers=headers)


def _counts(session):
    return (
        len(session.exec(select(Booking)).all()),
        len(session.exec(select(User)).all()),
        len(session.exec(select(BookingEvent)).all()),
    )


@pytest.fixture()
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr(EmailService, "send_booking_received_admin", lambda self, b, c: sent.append(("admin", b.id)))
    monkeypatch.setattr(EmailService, "send_booking_confirmation_client", lambda self, b, c: sent.append(("client", b.id)))
    return sent


# ── pricing ──────────────────────────────────────────────────────────────────

def test_weekday_total_comes_from_db_rules(client, session, pricing, booking_payload):
    pricing["headshot-basic"].base_price = Decimal("70")  # admin edit is the truth
    session.add(pricing["headshot-basic"])
    session.commit()
    resp = _post(client, booking_payload(addon_ids=["rush", "extra-edits"]))
    assert resp.status_code == 201
    assert Decimal(resp.json()["quote_total"]) == Decimal("145.00")
    assert resp.json()["package_id"] == "headshot-basic"


def test_weekend_surcharge_uses_pacific_date(client, pricing, booking_payload, weekend_on):
    sat = _post(client, booking_payload(
        start_time="2026-11-21T10:00:00", end_time="2026-11-21T10:30:00", addon_ids=["rush"]))
    assert Decimal(sat.json()["quote_total"]) == Decimal("132.25")  # (65+50) * 1.15

    # 2026-11-21T03:00Z is still Friday evening in Pacific: no surcharge
    fri_evening = _post(client, booking_payload(
        start_time="2026-11-21T03:00:00Z", end_time="2026-11-21T03:30:00Z", email="a@example.com"))
    assert Decimal(fri_evening.json()["quote_total"]) == Decimal("65.00")
    # 2026-11-22T03:00Z is Saturday evening in Pacific: surcharge applies
    sat_evening = _post(client, booking_payload(
        start_time="2026-11-22T03:00:00Z", end_time="2026-11-22T03:30:00Z", email="b@example.com"))
    assert Decimal(sat_evening.json()["quote_total"]) == Decimal("74.75")
    # Sunday 2026-11-22 10:00 Pacific
    sun = _post(client, booking_payload(
        start_time="2026-11-22T10:00:00-08:00", end_time="2026-11-22T10:30:00-08:00", email="c@example.com"))
    assert Decimal(sun.json()["quote_total"]) == Decimal("74.75")


def test_naive_times_are_pacific_and_stored_as_utc(client, session, pricing, booking_payload):
    body = _post(client, booking_payload()).json()
    booking = session.get(Booking, uuid.UUID(body["id"]))
    assert booking.start_time == datetime(2026, 11, 20, 18, 0)  # 10:00 PST
    assert booking.end_time == datetime(2026, 11, 20, 18, 30)


def test_addon_rows_carry_price_snapshots_that_survive_price_changes(
    client, session, pricing, booking_payload, as_admin, auth_state, users
):
    auth_state["user"] = users["client"]
    resp = _post(client, booking_payload(addon_ids=[str(pricing["rush"].id), "second-location"]))
    booking_id = uuid.UUID(resp.json()["id"])
    rows = session.exec(select(BookingAddon).where(BookingAddon.booking_id == booking_id)).all()
    assert {(r.pricing_rule_id, r.price_snapshot) for r in rows} == {
        (pricing["rush"].id, Decimal("50.00")), (pricing["second-location"].id, Decimal("40.00")),
    }
    event = session.exec(select(BookingEvent)).one()
    assert event.event_type == "booking_created"
    assert {a["slug"] for a in event.payload["addons"]} == {"rush", "second-location"}
    assert event.payload["package"]["slug"] == "headshot-basic"

    pricing["rush"].base_price = Decimal("999")
    session.add(pricing["rush"])
    session.commit()
    auth_state["user"] = users["admin"]
    detail = client.get(f"/api/v1/admin/bookings/{booking_id}").json()
    assert sorted(a["price"] for a in detail["addons"]) == [40.0, 50.0]
    assert Decimal(detail["quote_total"]) == Decimal("155.00")


def test_uuid_references_are_accepted_and_package_stored_as_slug(client, pricing, booking_payload):
    resp = _post(client, booking_payload(
        package_id=str(pricing["headshot-pro"].id), addon_ids=[str(pricing["rush"].id)]))
    assert resp.status_code == 201
    assert resp.json()["package_id"] == "headshot-pro"
    assert Decimal(resp.json()["quote_total"]) == Decimal("225.00")


def test_package_without_slug_is_stored_by_uuid(client, session, booking_payload):
    from app.models.pricing import PricingRule, RuleType

    rule = PricingRule(rule_type=RuleType.package, name="Custom", base_price=Decimal("10"))
    session.add(rule)
    session.commit()
    resp = _post(client, booking_payload(package_id=str(rule.id)))
    assert resp.status_code == 201 and resp.json()["package_id"] == str(rule.id)


@pytest.mark.parametrize(
    "overrides,status",
    [
        ({"package_id": "no-such-package"}, 404),
        ({"package_id": str(uuid.uuid4())}, 404),
        ({"addon_ids": ["no-such-addon"]}, 404),
        ({"package_id": "rush"}, 422),
        ({"addon_ids": ["headshot-pro"]}, 422),
        ({"shoot_type": "modeling"}, 422),
        ({"shoot_type": "  "}, 422),
        ({"addon_ids": ["rush", "rush"]}, 422),
        ({"end_time": "2026-11-20T10:00:00"}, 422),
        ({"end_time": "2026-11-20T09:00:00"}, 422),
    ],
)
def test_invalid_selection_never_creates_anything(client, session, pricing, booking_payload, overrides, status):
    before = _counts(session)
    resp = _post(client, booking_payload(**overrides))
    assert resp.status_code == status, resp.text
    assert _counts(session) == before == (0, 3, 0)


def test_inactive_rules_are_rejected(client, session, pricing, booking_payload):
    for slug in ("headshot-basic", "rush"):
        pricing[slug].active = False
        session.add(pricing[slug])
    session.commit()
    assert _post(client, booking_payload()).status_code == 422
    assert _post(client, booking_payload(package_id="headshot-pro", addon_ids=["rush"])).status_code == 422


# ── quote conversion ─────────────────────────────────────────────────────────

def _quote(client, **kw):
    body = {
        "session_id": "s1", "shoot_type": "headshots", "package_id": "headshot-basic",
        "addon_ids": ["rush"], "date": "2026-11-20", "location": "Riverside", **kw,
    }
    resp = client.post("/api/v1/quotes", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_quote_converts_to_booking_and_feeds_funnel(client, session, pricing, booking_payload, as_admin, auth_state, users):
    auth_state["user"] = users["client"]
    quote = _quote(client)
    resp = _post(client, booking_payload(quote_id=quote["id"], addon_ids=["rush"]))
    assert resp.status_code == 201
    assert Decimal(resp.json()["quote_total"]) == Decimal("115.00")
    stored = session.get(Quote, uuid.UUID(quote["id"]))
    assert str(stored.converted_to_booking_id) == resp.json()["id"]
    assert stored.user_id is not None

    auth_state["user"] = users["admin"]
    funnel = client.get("/api/v1/admin/analytics/funnel").json()
    assert funnel["quotes_started"] == 1 and funnel["quotes_converted"] == 1
    assert funnel["conversion_rate"] == 100.0
    assert client.get("/api/v1/admin/quotes").json() == []  # no longer an unconverted lead


def test_quote_total_and_addon_snapshots_are_honored_after_price_changes(
    client, session, pricing, booking_payload
):
    quote = _quote(client)
    for slug, price in (("headshot-basic", "500"), ("rush", "300")):
        pricing[slug].base_price = Decimal(price)
        session.add(pricing[slug])
    session.commit()
    resp = _post(client, booking_payload(quote_id=quote["id"], addon_ids=["rush"]))
    assert resp.status_code == 201
    assert Decimal(resp.json()["quote_total"]) == Decimal("115.00")
    row = session.exec(select(BookingAddon)).one()
    assert row.price_snapshot == Decimal("50.00")


def test_legacy_quote_with_string_addons_still_converts(client, session, pricing, booking_payload):
    quote = Quote(
        session_id="old", shoot_type="Headshots", package_id=str(pricing["headshot-basic"].id),
        addons=[str(pricing["rush"].id)], total=Decimal("115"),
        valid_until=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    session.add(quote)
    session.commit()
    resp = _post(client, booking_payload(quote_id=str(quote.id), addon_ids=["rush"]))
    assert resp.status_code == 201
    assert Decimal(resp.json()["quote_total"]) == Decimal("115.00")
    assert session.exec(select(BookingAddon)).one().price_snapshot == Decimal("50.00")


def test_quote_cannot_be_used_twice(client, session, pricing, booking_payload):
    quote = _quote(client)
    first = _post(client, booking_payload(quote_id=quote["id"], addon_ids=["rush"]))
    assert first.status_code == 201
    before = _counts(session)
    second = _post(client, booking_payload(
        quote_id=quote["id"], addon_ids=["rush"], start_time="2026-11-20T14:00:00",
        end_time="2026-11-20T14:30:00", email="x@example.com"))
    assert second.status_code == 409
    assert _counts(session) == before
    assert str(session.get(Quote, uuid.UUID(quote["id"])).converted_to_booking_id) == first.json()["id"]


def test_expired_quote_is_rejected(client, session, pricing, booking_payload):
    quote = _quote(client)
    row = session.get(Quote, uuid.UUID(quote["id"]))
    row.valid_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    session.add(row)
    session.commit()
    resp = _post(client, booking_payload(quote_id=quote["id"], addon_ids=["rush"]))
    assert resp.status_code == 409
    assert _counts(session)[0] == 0
    session.refresh(row)
    assert row.converted_to_booking_id is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"package_id": "headshot-pro"},
        {"addon_ids": []},
        {"addon_ids": ["rush", "extra-edits"]},
        {"addon_ids": ["extra-edits"]},
        {"shoot_type": "modeling", "package_id": "modeling-basic"},
    ],
)
def test_mismatched_quote_is_rejected(client, session, pricing, booking_payload, overrides):
    quote = _quote(client)
    payload = booking_payload(quote_id=quote["id"], addon_ids=["rush"])
    payload.update(overrides)
    resp = _post(client, payload)
    assert resp.status_code == 422, resp.text
    assert _counts(session)[0] == 0
    assert session.get(Quote, uuid.UUID(quote["id"])).converted_to_booking_id is None


@pytest.mark.parametrize("quote_id", ["sess-abc123", "not-a-uuid", "", str(uuid.uuid4())])
def test_placeholder_or_unknown_quote_id_is_rejected_not_ignored(
    client, session, pricing, booking_payload, quote_id
):
    resp = _post(client, booking_payload(quote_id=quote_id))
    assert resp.status_code == 422
    assert _counts(session)[0] == 0


def test_null_quote_id_prices_from_catalog(client, pricing, booking_payload):
    assert _post(client, booking_payload(quote_id=None)).status_code == 201


def test_weekday_quote_cannot_buy_a_weekend_slot(client, session, pricing, booking_payload):
    quote = _quote(client, date="2026-11-20")  # Friday
    resp = _post(client, booking_payload(
        quote_id=quote["id"], addon_ids=["rush"],
        start_time="2026-11-21T10:00:00", end_time="2026-11-21T10:30:00"))
    assert resp.status_code == 409
    assert _counts(session)[0] == 0


# ── conflicts ────────────────────────────────────────────────────────────────

def test_overlapping_booking_is_409_and_creates_nothing(client, session, pricing, booking_payload):
    assert _post(client, booking_payload()).status_code == 201
    before = _counts(session)
    for start, end in [("10:15", "10:45"), ("09:45", "10:15"), ("09:00", "11:00"), ("10:00", "10:30")]:
        resp = _post(client, booking_payload(
            start_time=f"2026-11-20T{start}:00", end_time=f"2026-11-20T{end}:00", email="late@example.com"))
        assert resp.status_code == 409, (start, end)
    assert _counts(session) == before
    assert session.exec(select(User).where(User.email == "late@example.com")).first() is None


def test_adjacent_bookings_are_allowed(client, pricing, booking_payload):
    assert _post(client, booking_payload()).status_code == 201
    after = _post(client, booking_payload(
        start_time="2026-11-20T10:30:00", end_time="2026-11-20T11:00:00", email="b@example.com"))
    before = _post(client, booking_payload(
        start_time="2026-11-20T09:30:00", end_time="2026-11-20T10:00:00", email="c@example.com"))
    assert after.status_code == 201 and before.status_code == 201


@pytest.mark.parametrize("status,blocks", [
    (BookingStatus.pending_confirmation, True), (BookingStatus.confirmed, True),
    (BookingStatus.deposit_paid, True), (BookingStatus.completed, True),
    (BookingStatus.cancelled, False), (BookingStatus.archived, False),
])
def test_only_blocking_statuses_conflict(client, pricing, booking_payload, db_booking, status, blocks):
    db_booking("2026-11-20T18:00:00", "2026-11-20T18:30:00", status=status)
    resp = _post(client, booking_payload())
    assert resp.status_code == (409 if blocks else 201)


def test_deleted_booking_does_not_block(client, pricing, booking_payload, db_booking):
    db_booking("2026-11-20T18:00:00", "2026-11-20T18:30:00", deleted_at=datetime(2026, 11, 1))
    assert _post(client, booking_payload()).status_code == 201


def test_conflict_check_handles_tz_aware_rows(client, pricing, booking_payload, db_booking):
    db_booking(datetime(2026, 11, 20, 18, 0, tzinfo=timezone.utc), datetime(2026, 11, 20, 18, 30, tzinfo=timezone.utc))
    assert _post(client, booking_payload()).status_code == 409
    assert _post(client, booking_payload(
        start_time="2026-11-20T18:00:00Z", end_time="2026-11-20T18:30:00Z", email="z@example.com")).status_code == 409


def test_postgres_takes_advisory_lock(monkeypatch):
    from app.services import scheduling

    executed = []

    class FakeDialect:
        name = "postgresql"

    class FakeBind:
        dialect = FakeDialect()

    class FakeSession:
        def get_bind(self):
            return FakeBind()

        def connection(self):
            return self

        def execute(self, stmt, params=None):
            executed.append((str(stmt), params))

    scheduling.acquire_schedule_lock(FakeSession())
    assert "pg_advisory_xact_lock" in executed[0][0]


# ── idempotency ──────────────────────────────────────────────────────────────

def test_same_key_same_payload_returns_same_booking_without_side_effects(
    client, session, pricing, booking_payload, emails
):
    first = _post(client, booking_payload(), key="abc-123")
    assert first.status_code == 201
    counts = _counts(session)
    sent = list(emails)
    again = _post(client, booking_payload(), key="abc-123")
    assert again.status_code == 201
    assert again.json()["id"] == first.json()["id"]
    assert _counts(session) == counts
    assert emails == sent and len(sent) == 2


def test_same_key_equivalent_payload_variants_match(client, session, pricing, booking_payload):
    first = _post(client, booking_payload(addon_ids=["rush", "extra-edits"], email="Dup@Example.com"), key="k1")
    again = _post(client, booking_payload(
        addon_ids=["extra-edits", "rush"], location=" Riverside ", email="dup@example.com",
        start_time="2026-11-20T18:00:00Z", end_time="2026-11-20T18:30:00Z"), key="k1")
    assert again.status_code == 201 and again.json()["id"] == first.json()["id"]


def test_same_key_different_payload_is_409(client, session, pricing, booking_payload):
    assert _post(client, booking_payload(), key="k2").status_code == 201
    before = _counts(session)
    for change in [
        {"start_time": "2026-11-20T12:00:00", "end_time": "2026-11-20T12:30:00"},
        {"addon_ids": ["rush"]},
        {"package_id": "headshot-pro"},
        {"email": "someone-else@example.com"},
        {"location": "Elsewhere"},
    ]:
        assert _post(client, booking_payload(**change), key="k2").status_code == 409, change
    assert _counts(session) == before


@pytest.mark.parametrize("key", ["", "x" * 129, "has space", "tab\t"])
def test_invalid_idempotency_key_is_422(client, pricing, booking_payload, key):
    resp = _post(client, booking_payload(), key=key) if key else client.post(
        "/api/v1/bookings", json=booking_payload(), headers={"Idempotency-Key": ""})
    assert resp.status_code == 422


def test_max_length_key_is_accepted_and_keys_are_independent(client, session, pricing, booking_payload):
    assert _post(client, booking_payload(), key="x" * 128).status_code == 201
    other = _post(client, booking_payload(
        start_time="2026-11-20T12:00:00", end_time="2026-11-20T12:30:00"), key="y")
    assert other.status_code == 201
    assert len(session.exec(select(Booking)).all()) == 2


def test_replay_works_even_if_pricing_changed_since(client, session, pricing, booking_payload):
    first = _post(client, booking_payload(), key="k3")
    pricing["headshot-basic"].active = False
    session.add(pricing["headshot-basic"])
    session.commit()
    again = _post(client, booking_payload(), key="k3")
    assert again.status_code == 201 and again.json()["id"] == first.json()["id"]


def test_unique_key_race_rereads_winner(client, session, pricing, booking_payload, monkeypatch):
    """Two requests pass the pre-check; the loser hits the unique index."""
    payload = booking_payload()
    real = public._create_booking
    winner = {}

    def racing(session_, payload_, start_utc, end_utc, key, fingerprint):
        # The competing request commits first...
        winner["booking"], _ = real(session_, payload_, start_utc, end_utc, key, fingerprint)
        # ...then ours fails on the unique constraint.
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: bookings.idempotency_key"))

    monkeypatch.setattr(public, "_create_booking", racing)
    resp = _post(client, payload, key="race")
    assert resp.status_code == 201
    assert resp.json()["id"] == str(winner["booking"].id)
    assert len(session.exec(select(Booking)).all()) == 1

    # Same race with a different payload => 409
    resp = _post(client, booking_payload(location="Elsewhere", start_time="2026-11-20T15:00:00",
                                         end_time="2026-11-20T15:30:00"), key="race")
    assert resp.status_code == 409


def test_booking_without_key_is_not_deduplicated(client, session, pricing, booking_payload):
    assert _post(client, booking_payload()).status_code == 201
    assert _post(client, booking_payload()).status_code == 409  # by conflict, not idempotency


def test_booking_create_emails_and_invalidates_availability(client, session, pricing, booking_payload, emails):
    first = client.get("/api/v1/availability?from=2026-11-20&to=2026-11-20").json()
    assert all(s["available"] for s in first)
    assert _post(client, booking_payload()).status_code == 201
    second = client.get("/api/v1/availability?from=2026-11-20&to=2026-11-20").json()
    assert [s["available"] for s in second].count(False) == 1
    assert [e[0] for e in emails] == ["admin", "client"]


def test_email_failure_does_not_fail_booking(client, session, pricing, booking_payload, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("resend down")

    monkeypatch.setattr(EmailService, "send_booking_received_admin", boom)
    assert _post(client, booking_payload()).status_code == 201
    assert len(session.exec(select(Booking)).all()) == 1
