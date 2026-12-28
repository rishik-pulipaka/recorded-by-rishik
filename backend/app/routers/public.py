import hashlib
import json
import logging
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated
import uuid
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from app.config import frontend_origin
from app.db import get_session
from app.models.pricing import PricingRule
from app.models.quote import Quote
from app.models.booking import Booking, BookingAddon, BookingEvent, BookingStatus
from app.models.user import User
from app.schemas.pricing import PricingRuleRead
from app.schemas.quote import QuoteRequest, QuoteResponse, AvailabilitySlot
from app.schemas.booking import BookingCreate, BookingRead, ContactFormSubmission
from app.services.quote_engine import (
    PricingValidationError,
    QuoteEngine,
    addon_snapshot,
    as_uuid,
    money,
    normalize_shoot_type,
)
from app.services import scheduling
from app.services.calendar import CalendarService
from app.services.email import EmailService, safely
from app.services.settings import notification_email
from app.services import cache

logger = logging.getLogger(__name__)

router = APIRouter()

PRICING_CACHE_KEY = "pricing:active"
PRICING_CACHE_TTL = 300  # seconds; admin pricing edits invalidate immediately
AVAILABILITY_CACHE_PREFIX = "availability:"
AVAILABILITY_CACHE_TTL = 120
MAX_AVAILABILITY_RANGE_DAYS = 31
MAX_IDEMPOTENCY_KEY_LENGTH = 128
_IDEMPOTENCY_KEY_RE = re.compile(r"^[\x21-\x7e]+$")  # printable ASCII, no spaces


@router.get("/pricing", response_model=list[PricingRuleRead])
def get_pricing(session: Session = Depends(get_session)):
    cached = cache.get_json(PRICING_CACHE_KEY)
    if cached is not None:
        return [PricingRuleRead(**item) for item in cached]
    rules = session.exec(
        select(PricingRule).where(PricingRule.active == True).order_by(PricingRule.sort_order)  # noqa: E712
    ).all()
    result = [PricingRuleRead.model_validate(rule) for rule in rules]
    cache.set_json(
        PRICING_CACHE_KEY,
        [r.model_dump(mode="json") for r in result],
        PRICING_CACHE_TTL,
    )
    return result


def _pricing_http_error(exc: PricingValidationError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post("/quotes", response_model=QuoteResponse)
def create_quote(req: QuoteRequest, session: Session = Depends(get_session)):
    engine = QuoteEngine(session)
    try:
        calc = engine.calculate_detailed(req.shoot_type, req.package_id, req.addon_ids, req.date, req.group_size)
    except PricingValidationError as exc:
        raise _pricing_http_error(exc) from exc

    # Persist for lead tracking
    quote = Quote(
        session_id=req.session_id,
        user_id=req.user_id,
        shoot_type=req.shoot_type,
        # Quote.package_id is a string column holding the rule UUID.
        package_id=str(calc.package.id),
        service_date=req.date,
        group_size=calc.group_size,
        addons=calc.addon_snapshots,
        total=calc.total,
        valid_until=calc.valid_until,
    )
    session.add(quote)
    session.commit()
    session.refresh(quote)

    return QuoteResponse(
        id=quote.id,
        package_id=calc.package.id,
        addon_ids=[a.id for a in calc.addons],
        line_items=calc.line_items,
        modifiers=calc.modifiers,
        subtotal=calc.subtotal,
        total=calc.total,
        valid_until=calc.valid_until,
    )


@router.get("/availability", response_model=list[AvailabilitySlot])
def get_availability(
    from_date: Annotated[date, Query(alias="from")],
    to_date: Annotated[date, Query(alias="to")],
    session: Session = Depends(get_session),
):
    if to_date < from_date:
        raise HTTPException(status_code=422, detail="'to' must not be before 'from'")
    if (to_date - from_date).days + 1 > MAX_AVAILABILITY_RANGE_DAYS:
        raise HTTPException(
            status_code=422,
            detail=f"Date range may not exceed {MAX_AVAILABILITY_RANGE_DAYS} days",
        )
    # Short TTL as a safety net; every write that changes availability
    # (booking created/confirmed/cancelled, business hours, calendar connect)
    # clears the whole availability: prefix immediately.
    cache_key = f"{AVAILABILITY_CACHE_PREFIX}{from_date.isoformat()}:{to_date.isoformat()}"
    cached = cache.get_json(cache_key)
    if cached is not None:
        return [AvailabilitySlot(**item) for item in cached]
    cal = CalendarService(session)
    slots = cal.get_available_slots(from_date, to_date)
    cache.set_json(cache_key, [s.model_dump(mode="json") for s in slots], AVAILABILITY_CACHE_TTL)
    return slots


def invalidate_availability_cache() -> None:
    cache.delete_prefix(AVAILABILITY_CACHE_PREFIX)


def _frontend_origin() -> str:
    """Frontend URL to redirect to after the OAuth callback."""
    return frontend_origin()


@router.get("/admin/settings/google-calendar/callback", include_in_schema=False)
def google_calendar_callback(
    code: str | None = None,
    state: str | None = None,
    session: Session = Depends(get_session),
):
    """OAuth redirect target. Google sends the user's browser here with a one-shot
    `code` after they grant calendar permission. We exchange it for a refresh
    token (stored in the settings table) and bounce the browser back to the
    admin settings page on the frontend.

    No auth dependency: Google's redirect is a top-level browser navigation
    that cannot carry a Bearer token. The single-use `state` issued to the admin
    by the connect endpoint is what proves this request belongs to them.
    """
    try:
        cal = CalendarService(session)
        if not code or not cal.consume_oauth_state(state):
            raise ValueError("Calendar connect was not started by the admin, or it expired")
        cal.exchange_code(code)
        invalidate_availability_cache()
        return RedirectResponse(
            url=f"{_frontend_origin()}/admin/settings?calendar=connected",
            status_code=302,
        )
    except Exception:
        logger.exception("Google Calendar connect failed")
        return RedirectResponse(
            url=f"{_frontend_origin()}/admin/settings?calendar=error",
            status_code=302,
        )


def _validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    if not key or len(key) > MAX_IDEMPOTENCY_KEY_LENGTH or not _IDEMPOTENCY_KEY_RE.match(key):
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key must be 1-{MAX_IDEMPOTENCY_KEY_LENGTH} printable ASCII characters",
        )
    return key


def _booking_fingerprint(payload: BookingCreate, start_utc: datetime, end_utc: datetime) -> str:
    """Hash of the normalized request, to tell a retry from a key reuse."""
    normalized = {
        "quote_id": (payload.quote_id or "").strip().lower() or None,
        "shoot_type": normalize_shoot_type(payload.shoot_type),
        "package_id": payload.package_id.strip().lower(),
        "addon_ids": sorted(a.strip().lower() for a in payload.addon_ids),
        "start": scheduling.to_db(start_utc).isoformat(),
        "end": scheduling.to_db(end_utc).isoformat(),
        "location": payload.location.strip(),
        "group_size": payload.group_size,
        "special_notes": (payload.special_notes or "").strip(),
        "name": payload.name.strip(),
        "email": str(payload.email).strip().lower(),
        "phone": payload.phone.strip(),
    }
    return hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()


def _replay_idempotent(existing: Booking, fingerprint: str) -> Booking:
    if existing.request_fingerprint != fingerprint:
        raise HTTPException(
            status_code=409,
            detail="Idempotency-Key was already used with a different request",
        )
    return existing


def _quote_addon_prices(quote: Quote) -> dict[str, Decimal]:
    """Snapshot prices by add-on id; legacy quotes (id strings) have none."""
    prices: dict[str, Decimal] = {}
    for item in quote.addons or []:
        if isinstance(item, dict) and item.get("id") and item.get("price") is not None:
            prices[str(item["id"])] = money(item["price"])
    return prices


def _quote_addon_ids(quote: Quote) -> set[str]:
    ids: set[str] = set()
    for item in quote.addons or []:
        ref = item.get("id") if isinstance(item, dict) else item
        uid = as_uuid(ref)
        ids.add(str(uid) if uid else str(ref))
    return ids


def _load_convertible_quote(session: Session, raw_id: str, calc, shoot_type: str) -> Quote:
    quote_uuid = as_uuid(raw_id)
    if quote_uuid is None:
        raise HTTPException(status_code=422, detail="quote_id must be a quote UUID or null")
    quote = session.exec(select(Quote).where(Quote.id == quote_uuid).with_for_update()).first()
    if quote is None:
        raise HTTPException(status_code=422, detail="Quote not found")
    if quote.converted_to_booking_id is not None:
        raise HTTPException(status_code=409, detail="Quote was already used for a booking")
    if scheduling.as_utc(quote.valid_until) < datetime.now(timezone.utc):
        raise HTTPException(status_code=409, detail="Quote has expired; request a new quote")
    if normalize_shoot_type(quote.shoot_type) != normalize_shoot_type(shoot_type):
        raise HTTPException(status_code=422, detail="Quote does not match the selected shoot type")
    quoted_pkg = (quote.package_id or "").strip()
    if quoted_pkg.lower() not in {str(calc.package.id), (calc.package.slug or "").lower()}:
        raise HTTPException(status_code=422, detail="Quote does not match the selected package")
    if _quote_addon_ids(quote) != {str(a.id) for a in calc.addons}:
        raise HTTPException(status_code=422, detail="Quote does not match the selected add-ons")
    if quote.group_size != calc.group_size:
        raise HTTPException(status_code=422, detail="Quote does not match the group size")
    if quote.service_date is not None and (quote.service_date.weekday() >= 5) != (calc.service_date.weekday() >= 5):
        raise HTTPException(
            status_code=409,
            detail="Quote was priced for a different kind of day (weekday/weekend); request a new quote",
        )
    return quote


@router.post("/bookings", response_model=BookingRead, status_code=201)
def create_booking(
    payload: BookingCreate,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    session: Session = Depends(get_session),
):
    key = _validate_idempotency_key(idempotency_key)

    # Naive client datetimes are Pacific wall time; everything else is UTC.
    start_utc = scheduling.client_input_to_utc(payload.start_time)
    end_utc = scheduling.client_input_to_utc(payload.end_time)
    if end_utc <= start_utc:
        raise HTTPException(status_code=422, detail="end_time must be after start_time")

    fingerprint = _booking_fingerprint(payload, start_utc, end_utc)
    if key:
        existing = session.exec(select(Booking).where(Booking.idempotency_key == key)).first()
        if existing is not None:
            return _replay_idempotent(existing, fingerprint)

    try:
        booking, user = _create_booking(session, payload, start_utc, end_utc, key, fingerprint)
    except IntegrityError:
        session.rollback()
        if key:
            existing = session.exec(select(Booking).where(Booking.idempotency_key == key)).first()
            if existing is not None:
                return _replay_idempotent(existing, fingerprint)
        raise HTTPException(status_code=409, detail="Booking could not be created; please retry")
    except Exception:
        session.rollback()
        raise

    invalidate_availability_cache()

    # Sent separately: a client address that bounces must not hide a booking from
    # the admin, and neither may undo the saved booking.
    email_svc = EmailService(notification_email(session))
    safely(email_svc.send_booking_received_admin, booking, user)
    safely(email_svc.send_booking_confirmation_client, booking, user)

    return booking


def _create_booking(
    session: Session,
    payload: BookingCreate,
    start_utc: datetime,
    end_utc: datetime,
    key: str | None,
    fingerprint: str,
) -> tuple[Booking, User]:
    shoot_type = payload.shoot_type.strip()

    # Price from the database; unknown/inactive/mismatched rules are 4xx.
    # The weekend modifier follows the Pacific calendar date of the start.
    try:
        calc = QuoteEngine(session).calculate_detailed(
            shoot_type, payload.package_id, payload.addon_ids, scheduling.business_date(start_utc), payload.group_size
        )
    except PricingValidationError as exc:
        raise _pricing_http_error(exc) from exc

    # Serialize check-then-insert across workers (Postgres advisory lock,
    # held until this transaction ends), then check for overlaps.
    scheduling.acquire_schedule_lock(session)

    quote: Quote | None = None
    if payload.quote_id is not None:
        quote = _load_convertible_quote(session, payload.quote_id, calc, shoot_type)

    if scheduling.find_conflict(session, start_utc, end_utc) is not None:
        raise HTTPException(status_code=409, detail="That time slot is no longer available")

    total = quote.total if quote is not None else calc.total
    quoted_prices = _quote_addon_prices(quote) if quote is not None else {}

    # Find or create client user
    user = session.exec(select(User).where(User.email == payload.email)).first()
    if not user:
        user = User(
            clerk_id=f"pending_{uuid.uuid4()}",
            email=payload.email,
            name=payload.name,
            phone=payload.phone,
        )
        session.add(user)
        session.flush()

    booking = Booking(
        client_id=user.id,
        shoot_type=shoot_type,
        # Slug when the rule has one (what the UI and existing rows use)
        package_id=calc.package.slug or str(calc.package.id),
        start_time=scheduling.to_db(start_utc),
        end_time=scheduling.to_db(end_utc),
        location=payload.location,
        group_size=calc.group_size,
        special_notes=payload.special_notes,
        quote_total=money(total),
        deposit_amount=0,
        idempotency_key=key,
        request_fingerprint=fingerprint if key else None,
    )
    session.add(booking)
    session.flush()

    addon_snapshots = []
    for addon in calc.addons:
        price = quoted_prices.get(str(addon.id), money(addon.base_price))
        session.add(BookingAddon(
            booking_id=booking.id,
            pricing_rule_id=addon.id,
            quantity=1,
            price_snapshot=price,
        ))
        addon_snapshots.append(addon_snapshot(addon, price))

    session.add(BookingEvent(
        booking_id=booking.id,
        event_type="booking_created",
        payload={
            "status": BookingStatus.pending_confirmation.value,
            "package": addon_snapshot(calc.package),
            "addons": addon_snapshots,
            "quote_id": str(quote.id) if quote is not None else None,
            "quote_total": str(money(total)),
            "group_size": calc.group_size,
        },
        created_by=user.id,
    ))

    if quote is not None:
        quote.converted_to_booking_id = booking.id
        if quote.user_id is None:
            quote.user_id = user.id
        session.add(quote)

    session.commit()
    session.refresh(booking)
    return booking, user


@router.post("/contact", status_code=204)
def contact_form(payload: ContactFormSubmission, session: Session = Depends(get_session)):
    # The message is not stored anywhere else, so never report success when the
    # email did not go out.
    if not safely(EmailService(notification_email(session)).send_contact_form, payload):
        raise HTTPException(status_code=502, detail="Your message could not be sent. Please email me directly.")
