"""Google Calendar integration and availability.

Stores the OAuth refresh token in the settings table under key
"google_calendar_token" as JSON: {"refresh_token": "...", "token_uri": "..."}

Business hours: the canonical stored shape is the one the admin settings UI
writes, under key "business_hours_ui":
  [{"day": 0-6 (0=Sunday), "open": "HH:MM", "close": "HH:MM", "enabled": bool}]
interpreted as Pacific wall-clock time. The legacy "business_hours" key
({"timezone", "days": [python weekday numbers], "start_hour", "end_hour"})
is still read when no UI-shaped value exists.

Availability = business hours minus (a) Google Calendar busy intervals and
(b) bookings in the database that block the schedule. Google failures fail
open, but database bookings always block.
"""

import secrets
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo
from sqlmodel import Session, select

from app.config import settings
from app.models.booking import BookingEvent
from app.models.settings import Setting
from app.schemas.quote import AvailabilitySlot
from app.services import scheduling

logger = logging.getLogger(__name__)

_OAUTH_STATE_KEY = "google_oauth_state"
_OAUTH_STATE_TTL = timedelta(minutes=15)
SCOPES = ["https://www.googleapis.com/auth/calendar"]
_REDIRECT_URI_PATH = "/api/v1/admin/settings/google-calendar/callback"

DEFAULT_TIMEZONE = "America/Los_Angeles"
_HHMM_LEN = 5


def default_business_hours_ui() -> list[dict]:
    # Sunday closed, Monday to Saturday 9 to 5. Edit on /admin/settings.
    return [
        {"day": i, "open": "09:00", "close": "17:00", "enabled": 1 <= i <= 6}
        for i in range(7)
    ]


def _parse_hhmm(value: Any) -> time | None:
    if not isinstance(value, str) or len(value) != _HHMM_LEN:
        return None
    try:
        return time(int(value[:2]), int(value[3:]))
    except ValueError:
        return None


def _hours_from_ui(value: Any) -> dict[int, tuple[time, time]] | None:
    """UI shape -> {python weekday: (open, close)}; None if malformed."""
    if not isinstance(value, list):
        return None
    hours: dict[int, tuple[time, time]] = {}
    for item in value:
        if not isinstance(item, dict):
            return None
        day, opens, closes = item.get("day"), _parse_hhmm(item.get("open")), _parse_hhmm(item.get("close"))
        if not isinstance(day, int) or isinstance(day, bool) or not 0 <= day <= 6:
            return None
        if opens is None or closes is None:
            return None
        if item.get("enabled") and opens < closes:
            hours[(day - 1) % 7] = (opens, closes)  # UI 0=Sun -> python 6=Sun
    return hours


def _hours_from_legacy(value: Any) -> tuple[ZoneInfo, dict[int, tuple[time, time]]] | None:
    if not isinstance(value, dict):
        return None
    try:
        tz = ZoneInfo(value.get("timezone", DEFAULT_TIMEZONE))
        opens, closes = time(int(value["start_hour"])), time(int(value["end_hour"]))
        days = {int(d) for d in value["days"]}  # python weekday numbers
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    if opens >= closes:
        return None
    return tz, {d: (opens, closes) for d in days if 0 <= d <= 6}


class CalendarService:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._creds = None

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _get_setting(self, key: str) -> Any:
        row = self._session.exec(select(Setting).where(Setting.key == key)).first()
        return row.value if row else None

    def _set_setting(self, key: str, value: Any) -> None:
        row = self._session.exec(select(Setting).where(Setting.key == key)).first()
        if row:
            row.value = value
            row.updated_at = datetime.now(timezone.utc)
        else:
            from app.models.settings import Setting as SettingModel
            row = SettingModel(key=key, value=value)
        self._session.add(row)
        self._session.commit()

    def _build_flow(self):
        from google_auth_oauthlib.flow import Flow
        return Flow.from_client_config(
            {
                "web": {
                    "client_id": settings.GOOGLE_CLIENT_ID,
                    "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            },
            scopes=SCOPES,
            redirect_uri=f"{settings.API_BASE_URL.rstrip('/')}{_REDIRECT_URI_PATH}",
        )

    def _get_service(self):
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        token_data = self._get_setting("google_calendar_token")
        if not token_data:
            return None

        creds = Credentials(
            token=None,
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=settings.GOOGLE_CLIENT_ID,
            client_secret=settings.GOOGLE_CLIENT_SECRET,
        )
        return build("calendar", "v3", credentials=creds)

    # ── Public API ────────────────────────────────────────────────────────────

    def is_connected(self) -> bool:
        token_data = self._get_setting("google_calendar_token")
        return bool(token_data and token_data.get("refresh_token"))

    def get_auth_url(self, login_hint: str | None = None) -> str:
        flow = self._build_flow()
        kwargs: dict = {
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
        }
        if login_hint:
            # Pre-selects this Google account on the consent screen, so the
            # admin's browser doesn't default to whatever account is signed in.
            kwargs["login_hint"] = login_hint
        # One-shot secret that proves the callback came from a connect this admin
        # started. Without it, anyone could link their own calendar.
        state = secrets.token_urlsafe(32)
        self._set_setting(_OAUTH_STATE_KEY, {
            "state": state,
            "expires_at": (datetime.now(timezone.utc) + _OAUTH_STATE_TTL).isoformat(),
        })
        auth_url, _ = flow.authorization_url(state=state, **kwargs)
        return auth_url

    def consume_oauth_state(self, state: str | None) -> bool:
        """True once for the state issued by the latest get_auth_url call."""
        saved = self._get_setting(_OAUTH_STATE_KEY) or {}
        expected, expires = saved.get("state"), saved.get("expires_at")
        if not (state and expected and expires and secrets.compare_digest(state.encode(), expected.encode())):
            return False
        self._set_setting(_OAUTH_STATE_KEY, {})
        return datetime.now(timezone.utc) < datetime.fromisoformat(expires)

    def exchange_code(self, code: str) -> None:
        flow = self._build_flow()
        flow.fetch_token(code=code)
        creds = flow.credentials
        self._set_setting("google_calendar_token", {
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri,
        })

    def _business_hours(self) -> tuple[ZoneInfo, dict[int, tuple[time, time]]]:
        """(timezone, {python weekday: (open, close)}) from settings."""
        ui = self._get_setting("business_hours_ui")
        if ui is not None:
            hours = _hours_from_ui(ui)
            if hours is not None:
                return ZoneInfo(DEFAULT_TIMEZONE), hours
            logger.warning("Ignoring malformed business_hours_ui setting")
        legacy = _hours_from_legacy(self._get_setting("business_hours"))
        if legacy is not None:
            return legacy
        return ZoneInfo(DEFAULT_TIMEZONE), _hours_from_ui(default_business_hours_ui()) or {}

    def effective_business_hours_ui(self) -> list[dict]:
        """The schedule actually in force, in the admin UI's shape."""
        ui = self._get_setting("business_hours_ui")
        if ui is not None and _hours_from_ui(ui) is not None:
            return ui
        _, hours = self._business_hours()
        result = []
        for day in range(7):
            opens, closes = hours.get((day - 1) % 7, (time(9, 0), time(19, 0)))
            result.append({
                "day": day,
                "open": opens.strftime("%H:%M"),
                "close": closes.strftime("%H:%M"),
                "enabled": (day - 1) % 7 in hours,
            })
        return result

    def get_available_slots(
        self, from_date: date, to_date: date
    ) -> list[AvailabilitySlot]:
        tz, hours = self._business_hours()
        slots: list[AvailabilitySlot] = []

        service = self._get_service()

        # Bookings already in the database block time regardless of whether
        # Google Calendar is connected or reachable.
        range_start = datetime.combine(from_date, time(0, 0), tzinfo=tz)
        range_end = datetime.combine(to_date + timedelta(days=1), time(0, 0), tzinfo=tz)
        db_busy = scheduling.blocking_intervals(self._session, range_start, range_end)

        # Business hours are wall-clock times in the business timezone
        # (e.g. 9:00 America/Los_Angeles), NOT UTC. Building the day window
        # in UTC shifted the freebusy check and every returned slot by the
        # UTC offset (7-8 hours), so availability was computed against the
        # wrong part of the day.
        current = from_date
        while current <= to_date:
            day_hours = hours.get(current.weekday())
            if day_hours is None:
                current += timedelta(days=1)
                continue

            day_start = datetime.combine(current, day_hours[0], tzinfo=tz)
            day_end = datetime.combine(current, day_hours[1], tzinfo=tz)

            google_busy: list[tuple[datetime, datetime]] = []
            if service:
                try:
                    resp = service.freebusy().query(body={
                        "timeMin": day_start.isoformat(),
                        "timeMax": day_end.isoformat(),
                        "items": [{"id": "primary"}],
                    }).execute()
                    for b in resp.get("calendars", {}).get("primary", {}).get("busy", []):
                        google_busy.append((
                            scheduling.as_utc(datetime.fromisoformat(b["start"])),
                            scheduling.as_utc(datetime.fromisoformat(b["end"])),
                        ))
                except Exception:
                    logger.warning("Google freebusy query failed; using database bookings only")
                    google_busy = []

            busy = google_busy + db_busy

            # Hourly slots that fit entirely inside the day's hours
            slot_time = day_start
            while slot_time + timedelta(hours=1) <= day_end:
                slot_end = slot_time + timedelta(hours=1)
                slot_start_utc = scheduling.as_utc(slot_time)
                slot_end_utc = scheduling.as_utc(slot_end)
                is_busy = any(b_start < slot_end_utc and b_end > slot_start_utc for b_start, b_end in busy)
                slots.append(AvailabilitySlot(
                    start=slot_time,
                    end=slot_end,
                    available=not is_busy,
                ))
                slot_time = slot_end

            current += timedelta(days=1)

        return slots

    def create_booking_event(self, booking: Any, client: Any) -> str | None:
        """Create the Google Calendar event and persist its id on the booking.

        Call this AFTER the caller's own transaction has committed: it
        commits, and the only pending changes at that point are the
        calendar_event_id update and its audit event.
        """
        if getattr(booking, "calendar_event_id", None):
            return booking.calendar_event_id
        service = self._get_service()
        if not service:
            return None

        # Ensure datetimes carry explicit UTC offset so Google Calendar doesn't
        # misinterpret them as local time (naive datetimes + a timeZone hint
        # would shift the event by hours).
        def _utc_iso(dt: datetime) -> str:
            return scheduling.as_utc(dt).isoformat()

        event = {
            "summary": f"📸 {client.name} — {booking.shoot_type}",
            "description": (
                f"Client: {client.name}\n"
                f"Email: {client.email}\n"
                f"Phone: {client.phone or 'N/A'}\n"
                f"Shoot: {booking.shoot_type}\n"
                f"Package: {booking.package_id}\n"
                f"Location: {booking.location}\n"
                f"Notes: {booking.special_notes or 'None'}"
            ),
            "start": {"dateTime": _utc_iso(booking.start_time)},
            "end": {"dateTime": _utc_iso(booking.end_time)},
        }
        created = service.events().insert(calendarId="primary", body=event).execute()
        event_id: str = created.get("id", "")
        if not event_id:
            return None

        try:
            booking.calendar_event_id = event_id
            booking.updated_at = datetime.now(timezone.utc)
            self._session.add(booking)
            self._session.add(BookingEvent(
                booking_id=booking.id,
                event_type="calendar_event_created",
                payload={},
            ))
            self._session.commit()
        except Exception:
            # Don't leave an orphaned Google event we have no record of.
            self._session.rollback()
            self.delete_booking_event(event_id)
            raise

        return event_id

    def delete_booking_event(self, event_id: str) -> None:
        service = self._get_service()
        if not service or not event_id:
            return
        try:
            service.events().delete(calendarId="primary", eventId=event_id).execute()
        except Exception:
            pass
