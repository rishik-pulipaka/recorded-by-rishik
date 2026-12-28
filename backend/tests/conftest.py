"""Test fixtures: the whole API runs against a throwaway SQLite database.

Env must be set before any app module is imported (settings are read at
import time). Auth is overridden at the dependency level: tests act as a
chosen user without minting Clerk JWTs, which keeps the suite hermetic
while still exercising every router, service, and the real DB layer.
"""

import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("CLERK_JWKS_URL", "https://example.com/jwks")
os.environ.setdefault("CLERK_SECRET_KEY", "test-secret")
os.environ.setdefault("ENVIRONMENT", "test")

import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from app.main import app
from app.db import get_session
from app.auth import get_current_user, get_admin_user
from app.models.user import User
from app.seed import seed_pricing
from app.models.pricing import PricingRule
from app.services import cache
from app.services.calendar import CalendarService


@pytest.fixture()
def engine():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(eng)
    yield eng
    SQLModel.metadata.drop_all(eng)


@pytest.fixture()
def session(engine):
    with Session(engine) as s:
        yield s


@pytest.fixture()
def users(session):
    client = User(clerk_id="clerk_client", email="client@example.com", name="Casey Client")
    other = User(clerk_id="clerk_other", email="other@example.com", name="Ollie Other")
    admin = User(
        clerk_id="clerk_admin", email="admin@example.com", name="Rishik Admin", role="admin"
    )
    session.add_all([client, other, admin])
    session.commit()
    for u in (client, other, admin):
        session.refresh(u)
    return {"client": client, "other": other, "admin": admin}


@pytest.fixture()
def auth_state(users):
    """Which user the overridden auth dependencies 'see'."""
    return {"user": users["client"]}


@pytest.fixture()
def client(session, auth_state):
    def override_session():
        yield session

    def override_current_user():
        return auth_state["user"]

    def override_admin_user():
        user = auth_state["user"]
        if user.role != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required"
            )
        return user

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_current_user] = override_current_user
    app.dependency_overrides[get_admin_user] = override_admin_user
    cache.reset_for_tests()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    cache.reset_for_tests()


@pytest.fixture()
def pricing(session):
    """Seed the production pricing catalog; returns the rules keyed by slug."""
    seed_pricing(session)
    return {r.slug: r for r in session.exec(select(PricingRule)).all() if r.slug}


@pytest.fixture()
def weekend_on(session, pricing):
    """The weekend surcharge ships switched off; these tests cover the feature."""
    rule = pricing["weekend-surcharge"]
    rule.active = True
    session.add(rule)
    session.commit()


@pytest.fixture()
def booking_payload():
    """Factory for POST /bookings bodies (Friday 2026-11-20 10:00 Pacific by default)."""

    def make(**overrides):
        payload = {
            "shoot_type": "headshots",
            "package_id": "headshot-basic",
            "addon_ids": [],
            "start_time": "2026-11-20T10:00:00",
            "end_time": "2026-11-20T10:30:00",
            "location": "Riverside",
            "name": "New Client",
            "email": "new@example.com",
            "phone": "555-0100",
        }
        payload.update(overrides)
        return payload

    return make


@pytest.fixture()
def db_booking(session, users):
    """Factory inserting a Booking directly (times are naive UTC)."""
    from datetime import datetime
    from app.models.booking import Booking, BookingStatus

    def make(start, end, status=BookingStatus.pending_confirmation, owner="client", **kw):
        b = Booking(
            client_id=users[owner].id,
            shoot_type="headshots",
            package_id="headshot-basic",
            start_time=start if isinstance(start, datetime) else datetime.fromisoformat(start),
            end_time=end if isinstance(end, datetime) else datetime.fromisoformat(end),
            location="Riverside",
            status=status,
            **kw,
        )
        session.add(b)
        session.commit()
        session.refresh(b)
        return b

    return make


@pytest.fixture()
def as_admin(auth_state, users):
    auth_state["user"] = users["admin"]
    return users["admin"]


class FakeGoogle:
    """Minimal stand-in for the Google Calendar API client."""

    def __init__(self, busy=None, fail=False):
        self.busy, self.fail = busy or [], fail
        self.inserted, self.deleted = [], []

    def freebusy(self):
        outer = self

        class Q:
            def query(self, body):
                class E:
                    def execute(self_inner):
                        if outer.fail:
                            raise RuntimeError("google down")
                        return {"calendars": {"primary": {"busy": outer.busy}}}
                return E()
        return Q()

    def events(self):
        outer = self

        class Ev:
            def insert(self, calendarId, body):
                class E:
                    def execute(self_inner):
                        outer.inserted.append(body)
                        return {"id": f"evt-{len(outer.inserted)}"}
                return E()

            def delete(self, calendarId, eventId):
                class E:
                    def execute(self_inner):
                        outer.deleted.append(eventId)
                return E()
        return Ev()


@pytest.fixture()
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(CalendarService, "_get_service", lambda self: fake)
    return fake
