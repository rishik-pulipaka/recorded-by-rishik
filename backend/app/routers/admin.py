import logging
import uuid
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select, func
from app.db import get_session
from app.auth import get_admin_user
from app.models.user import User
from app.models.booking import Booking, BookingAddon, BookingEvent, BookingStatus
from app.models.deliverable import Deliverable
from app.models.message import Message
from app.models.pricing import PricingRule
from app.models.quote import Quote
from app.models.settings import Setting
from app.schemas.booking import (
    BookingRead,
    BookingDetailRead,
    BookingAdminUpdate,
    BookingEventRead,
    MessageRead,
    MessageCreate,
    MessageDetailRead,
    ClientSummary,
    AddonSummary,
    DeliverableComplete,
    DeliverableCreate,
    DeliverableDownload,
    DeliverableRead,
)
from app.schemas.pricing import PricingRuleCreate, PricingRuleRead, PricingRuleUpdate
from app.schemas.user import UserRead
from app.schemas.settings import AdminSettingsUpdate, validate_business_hours
from app.services.calendar import CalendarService
from app.services.email import EmailService, safely
from app.services.settings import notification_email
from app.services import cache, scheduling, storage
from app.services.deliverables import build_download
from app.services.quote_engine import money
from app.schemas.upload import PresignRequest, PresignResponse
from app.routers.public import PRICING_CACHE_KEY, invalidate_availability_cache

UPLOAD_URL_TTL = 900

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_admin_user)])


# ── Bookings ──────────────────────────────────────────────────────────────────

@router.get("/bookings", response_model=list[BookingRead])
def list_bookings(
    status: BookingStatus | None = None,
    from_date: datetime | None = Query(default=None, alias="from"),
    to_date: datetime | None = Query(default=None, alias="to"),
    session: Session = Depends(get_session),
):
    q = select(Booking).where(Booking.deleted_at == None)  # noqa: E711
    if status:
        q = q.where(Booking.status == status)
    if from_date:
        q = q.where(Booking.start_time >= from_date)
    if to_date:
        q = q.where(Booking.start_time <= to_date)
    return session.exec(q.order_by(Booking.start_time.desc())).all()


@router.get("/bookings/{booking_id}", response_model=BookingDetailRead)
def get_booking(booking_id: uuid.UUID, session: Session = Depends(get_session)):
    booking = session.get(Booking, booking_id)
    if not booking or booking.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Booking not found")

    client = session.get(User, booking.client_id)
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")

    # Addons: join booking_addons → pricing_rules for name
    addon_rows = session.exec(
        select(BookingAddon, PricingRule)
        .join(PricingRule, BookingAddon.pricing_rule_id == PricingRule.id)
        .where(BookingAddon.booking_id == booking_id)
    ).all()
    addons = [AddonSummary(name=rule.name, price=float(addon.price_snapshot)) for addon, rule in addon_rows]

    # Messages with sender name + admin flag
    msg_rows = session.exec(
        select(Message, User)
        .join(User, Message.sender_id == User.id)
        .where(Message.booking_id == booking_id)
        .order_by(Message.created_at)
    ).all()
    messages = [
        MessageDetailRead(
            id=msg.id,
            sender_name=sender.name,
            body=msg.body,
            created_at=msg.created_at,
            is_admin=sender.role == "admin",
        )
        for msg, sender in msg_rows
    ]

    events = session.exec(
        select(BookingEvent)
        .where(BookingEvent.booking_id == booking_id)
        .order_by(BookingEvent.created_at)
    ).all()

    deliverable = session.exec(
        select(Deliverable).where(Deliverable.booking_id == booking_id)
    ).first()

    return BookingDetailRead(
        **booking.model_dump(),
        client=ClientSummary(id=client.id, name=client.name, email=client.email, phone=client.phone),
        addons=addons,
        messages=messages,
        events=events,
        deliverable=deliverable,
    )


def _active_booking_or_404(session: Session, booking_id: uuid.UUID) -> Booking:
    booking = session.get(Booking, booking_id)
    if not booking or booking.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Booking not found")
    return booking


def _release_calendar_event(session: Session, booking: Booking) -> None:
    if booking.calendar_event_id:
        try:
            CalendarService(session).delete_booking_event(booking.calendar_event_id)
        except Exception:
            pass


@router.patch("/bookings/{booking_id}", response_model=BookingRead)
def update_booking(
    booking_id: uuid.UUID,
    payload: BookingAdminUpdate,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session),
):
    booking = _active_booking_or_404(session, booking_id)
    old_status = booking.status
    new_status = payload.status
    status_changed = new_status is not None and new_status != old_status

    # ── Validate everything before mutating anything ─────────────────────────
    if status_changed:
        if not scheduling.can_transition(old_status, new_status):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot change status from {old_status.value} to {new_status.value}",
            )
        if new_status == BookingStatus.confirmed:
            # Legacy data may contain overlapping pending bookings; only one
            # of them may be confirmed.
            scheduling.acquire_schedule_lock(session)
            if scheduling.find_conflict(session, booking.start_time, booking.end_time, exclude_booking_id=booking.id):
                session.rollback()
                raise HTTPException(
                    status_code=409,
                    detail="Another booking already occupies this time slot",
                )

    # ── Work out what actually changes ───────────────────────────────────────
    update_payload: dict = {}
    if payload.internal_notes is not None and payload.internal_notes != booking.internal_notes:
        update_payload["internal_notes"] = {"changed": True}  # value not copied into the log
    if payload.deposit_amount is not None and money(payload.deposit_amount) != money(booking.deposit_amount):
        update_payload["deposit_amount"] = {
            "from": str(money(booking.deposit_amount)),
            "to": str(money(payload.deposit_amount)),
        }
    if payload.balance_paid is not None and payload.balance_paid != booking.balance_paid:
        update_payload["balance_paid"] = {"from": booking.balance_paid, "to": payload.balance_paid}

    if not status_changed and not update_payload:
        return booking

    # ── Apply ────────────────────────────────────────────────────────────────
    if status_changed:
        booking.status = new_status
    if "internal_notes" in update_payload:
        booking.internal_notes = payload.internal_notes
    if "deposit_amount" in update_payload:
        booking.deposit_amount = money(payload.deposit_amount)
    if "balance_paid" in update_payload:
        booking.balance_paid = payload.balance_paid
    booking.updated_at = datetime.now(timezone.utc)
    session.add(booking)

    if status_changed:
        session.add(BookingEvent(
            booking_id=booking_id,
            event_type="status_changed",
            payload={"from": old_status.value, "to": new_status.value},
            created_by=admin.id,
        ))
    if update_payload:
        session.add(BookingEvent(
            booking_id=booking_id,
            event_type="booking_updated",
            payload={"fields": sorted(update_payload), **update_payload},
            created_by=admin.id,
        ))

    session.commit()
    session.refresh(booking)

    # ── Side effects after the commit: failures never roll the booking back ──
    if status_changed:
        invalidate_availability_cache()
        if new_status == BookingStatus.confirmed:
            client = session.get(User, booking.client_id)
            if client:
                safely(EmailService(notification_email(session)).send_booking_confirmed_client, booking, client)
                try:
                    CalendarService(session).create_booking_event(booking, client)
                except Exception:
                    logger.exception("Calendar event failed for booking %s", booking.id)
        elif new_status == BookingStatus.cancelled or (
            new_status == BookingStatus.archived and old_status != BookingStatus.completed
        ):
            _release_calendar_event(session, booking)
            if new_status == BookingStatus.cancelled:
                _notify_cancelled(session, booking)
        session.refresh(booking)
    return booking


@router.delete("/bookings/{booking_id}", status_code=204)
def cancel_booking(
    booking_id: uuid.UUID,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session),
):
    booking = _active_booking_or_404(session, booking_id)
    old_status = booking.status
    if old_status == BookingStatus.cancelled or not scheduling.can_transition(old_status, BookingStatus.cancelled):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel a booking that is {old_status.value}",
        )
    now = datetime.now(timezone.utc)
    booking.status = BookingStatus.cancelled
    booking.deleted_at = now
    booking.updated_at = now
    session.add(BookingEvent(
        booking_id=booking_id,
        event_type="booking_cancelled",
        payload={"from": old_status.value},
        created_by=admin.id,
    ))
    session.add(booking)
    session.commit()
    invalidate_availability_cache()
    _release_calendar_event(session, booking)
    _notify_cancelled(session, booking)


@router.get("/bookings/{booking_id}/events", response_model=list[BookingEventRead])
def get_booking_events(booking_id: uuid.UUID, session: Session = Depends(get_session)):
    return session.exec(
        select(BookingEvent)
        .where(BookingEvent.booking_id == booking_id)
        .order_by(BookingEvent.created_at)
    ).all()


@router.get("/bookings/{booking_id}/messages", response_model=list[MessageRead])
def get_booking_messages(booking_id: uuid.UUID, session: Session = Depends(get_session)):
    return session.exec(
        select(Message)
        .where(Message.booking_id == booking_id)
        .order_by(Message.created_at)
    ).all()


@router.post("/bookings/{booking_id}/messages", response_model=MessageDetailRead, status_code=201)
def send_message(
    booking_id: uuid.UUID,
    payload: MessageCreate,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session),
):
    booking = session.get(Booking, booking_id)
    if not booking or booking.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Booking not found")
    msg = Message(booking_id=booking_id, sender_id=admin.id, body=payload.body)
    session.add(msg)
    session.commit()
    session.refresh(msg)
    return MessageDetailRead(
        id=msg.id,
        sender_name=admin.name,
        body=msg.body,
        created_at=msg.created_at,
        is_admin=True,
    )


def _notify_deliverable(session: Session, booking: Booking, deliverable: Deliverable) -> None:
    """Email the client after the commit; failures are logged, not raised."""
    client = session.get(User, booking.client_id)
    if client:
        safely(EmailService(notification_email(session)).send_deliverables_ready, booking, client, deliverable)


def _notify_cancelled(session: Session, booking: Booking) -> None:
    client = session.get(User, booking.client_id)
    if client:
        safely(EmailService(notification_email(session)).send_booking_cancelled, booking, client)


@router.post("/bookings/{booking_id}/deliverables", response_model=DeliverableRead, status_code=201)
def attach_deliverables(
    booking_id: uuid.UUID,
    payload: DeliverableCreate,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session),
):
    """Attach (or replace) the external gallery link. Any S3 file already
    attached to the booking is preserved."""
    booking = _active_booking_or_404(session, booking_id)
    deliverable = session.exec(select(Deliverable).where(Deliverable.booking_id == booking_id)).first()
    replaced = deliverable is not None
    if deliverable is None:
        deliverable = Deliverable(booking_id=booking_id)
    deliverable.gallery_url = payload.gallery_url
    if "notes" in payload.model_fields_set:
        deliverable.notes = payload.notes
    deliverable.delivered_at = datetime.now(timezone.utc)
    session.add(deliverable)
    session.add(BookingEvent(
        booking_id=booking_id,
        event_type="deliverable_uploaded",
        payload={"kind": "gallery_url", "replaced": replaced},
        created_by=admin.id,
    ))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Deliverable was modified concurrently; retry")
    session.refresh(deliverable)
    _notify_deliverable(session, booking, deliverable)
    return deliverable


@router.post("/bookings/{booking_id}/deliverables/complete", response_model=DeliverableRead, status_code=201)
def complete_deliverable_upload(
    booking_id: uuid.UUID,
    payload: DeliverableComplete,
    response: Response,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session),
):
    """Record a finished presigned upload after verifying the object in S3."""
    booking = _active_booking_or_404(session, booking_id)
    if not storage.s3_enabled():
        raise HTTPException(status_code=503, detail="S3 storage is not configured")

    try:
        filename = storage.validate_filename(payload.filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    content_type = storage.normalize_content_type(payload.content_type)
    if not storage.is_allowed_content_type(content_type):
        raise HTTPException(status_code=422, detail=f"Content type not allowed: {content_type}")
    if payload.size_bytes > storage.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=422, detail="File exceeds the maximum upload size")
    if not storage.key_belongs_to_booking(payload.key, booking_id):
        raise HTTPException(status_code=422, detail="Key does not belong to this booking")

    try:
        head = storage.head_object(payload.key)
    except storage.ObjectNotFound:
        raise HTTPException(status_code=404, detail="Uploaded object not found in storage")
    except storage.StorageError:
        raise HTTPException(status_code=502, detail="Storage backend error")
    if head["size_bytes"] != payload.size_bytes:
        raise HTTPException(status_code=409, detail="Uploaded object size does not match size_bytes")
    if head["content_type"] != content_type:
        raise HTTPException(status_code=409, detail="Uploaded object content type does not match content_type")
    if head["metadata"].get(storage.BOOKING_ID_METADATA) != str(booking_id):
        raise HTTPException(status_code=409, detail="Uploaded object is not tagged for this booking")

    deliverable = session.exec(select(Deliverable).where(Deliverable.booking_id == booking_id)).first()
    unchanged = (
        deliverable is not None
        and deliverable.s3_key == payload.key
        and deliverable.size_bytes == payload.size_bytes
        and deliverable.content_type == content_type
        and deliverable.original_filename == filename
    )
    if unchanged:
        # Retried completion: nothing new to record or announce.
        if "notes" in payload.model_fields_set and payload.notes != deliverable.notes:
            deliverable.notes = payload.notes
            session.add(deliverable)
            session.commit()
            session.refresh(deliverable)
        response.status_code = 200
        return deliverable

    replaced = deliverable is not None and deliverable.s3_key is not None
    if deliverable is None:
        deliverable = Deliverable(booking_id=booking_id)
    deliverable.s3_key = payload.key
    deliverable.original_filename = filename
    deliverable.content_type = content_type
    deliverable.size_bytes = payload.size_bytes
    if "notes" in payload.model_fields_set:
        deliverable.notes = payload.notes
    deliverable.delivered_at = datetime.now(timezone.utc)
    session.add(deliverable)
    session.add(BookingEvent(
        booking_id=booking_id,
        event_type="deliverable_uploaded",
        payload={
            "kind": "s3",
            "filename": filename,
            "content_type": content_type,
            "size_bytes": payload.size_bytes,
            "replaced": replaced,
        },
        created_by=admin.id,
    ))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Deliverable was modified concurrently; retry")
    session.refresh(deliverable)
    _notify_deliverable(session, booking, deliverable)
    return deliverable


@router.get("/bookings/{booking_id}/deliverables/download", response_model=DeliverableDownload)
def admin_download_deliverable(booking_id: uuid.UUID, session: Session = Depends(get_session)):
    booking = session.get(Booking, booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    deliverable = session.exec(select(Deliverable).where(Deliverable.booking_id == booking_id)).first()
    return build_download(deliverable)


# ── Clients ───────────────────────────────────────────────────────────────────

@router.get("/clients", response_model=list[UserRead])
def list_clients(session: Session = Depends(get_session)):
    return session.exec(
        select(User).where(User.role == "client", User.deleted_at == None)  # noqa: E711
    ).all()


@router.get("/clients/{client_id}", response_model=UserRead)
def get_client(client_id: uuid.UUID, session: Session = Depends(get_session)):
    user = session.get(User, client_id)
    if not user or user.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Client not found")
    return user


@router.get("/clients/{client_id}/bookings", response_model=list[BookingRead])
def client_bookings(client_id: uuid.UUID, session: Session = Depends(get_session)):
    return session.exec(
        select(Booking)
        .where(Booking.client_id == client_id, Booking.deleted_at == None)  # noqa: E711
        .order_by(Booking.start_time.desc())
    ).all()


# ── Quotes (unconverted leads) ────────────────────────────────────────────────

@router.get("/quotes")
def list_unconverted_quotes(session: Session = Depends(get_session)):
    return session.exec(
        select(Quote)
        .where(Quote.converted_to_booking_id == None)  # noqa: E711
        .order_by(Quote.created_at.desc())
        .limit(100)
    ).all()


# ── Pricing ───────────────────────────────────────────────────────────────────

def _ensure_slug_free(session: Session, slug: str | None, exclude_id: uuid.UUID | None = None) -> None:
    if slug is None:
        return
    q = select(PricingRule).where(PricingRule.slug == slug)
    if exclude_id is not None:
        q = q.where(PricingRule.id != exclude_id)
    if session.exec(q).first() is not None:
        raise HTTPException(status_code=409, detail=f"Slug '{slug}' is already in use")


@router.get("/pricing-rules", response_model=list[PricingRuleRead])
def list_pricing_rules(session: Session = Depends(get_session)):
    """All pricing rules for the admin editor, including inactive ones."""
    return session.exec(
        select(PricingRule).order_by(PricingRule.rule_type, PricingRule.sort_order, PricingRule.name)
    ).all()


@router.post("/pricing-rules", response_model=PricingRuleRead, status_code=201)
def create_pricing_rule(
    payload: PricingRuleCreate, session: Session = Depends(get_session)
):
    _ensure_slug_free(session, payload.slug)
    rule = PricingRule(**payload.model_dump())
    session.add(rule)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Slug is already in use")
    session.refresh(rule)
    cache.delete(PRICING_CACHE_KEY)
    return rule


_NON_NULLABLE_RULE_FIELDS = {"name", "base_price", "unit", "active", "sort_order"}


@router.patch("/pricing-rules/{rule_id}", response_model=PricingRuleRead)
def update_pricing_rule(
    rule_id: uuid.UUID,
    payload: PricingRuleUpdate,
    session: Session = Depends(get_session),
):
    rule = session.get(PricingRule, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Pricing rule not found")
    changes = payload.model_dump(exclude_unset=True)
    for field in _NON_NULLABLE_RULE_FIELDS & changes.keys():
        if changes[field] is None:
            raise HTTPException(status_code=422, detail=f"{field} cannot be null")
    if "slug" in changes:
        _ensure_slug_free(session, changes["slug"], exclude_id=rule.id)
    for field, value in changes.items():
        setattr(rule, field, value)
    rule.updated_at = datetime.now(timezone.utc)
    session.add(rule)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Slug is already in use")
    session.refresh(rule)
    cache.delete(PRICING_CACHE_KEY)
    return rule


@router.delete("/pricing-rules/{rule_id}", status_code=204)
def delete_pricing_rule(rule_id: uuid.UUID, session: Session = Depends(get_session)):
    rule = session.get(PricingRule, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Pricing rule not found")
    rule.active = False
    rule.updated_at = datetime.now(timezone.utc)
    session.add(rule)
    session.commit()
    cache.delete(PRICING_CACHE_KEY)


# ── Uploads (S3) ────────────────────────────────────────────────────────────

@router.post("/uploads/presign", response_model=PresignResponse)
def presign_upload(payload: PresignRequest, session: Session = Depends(get_session)):
    """Presigned S3 PUT URL for a booking's deliverable file. The browser
    uploads bytes straight to S3 (this API never proxies file content), then
    calls .../deliverables/complete so the upload is verified and recorded."""
    if not storage.s3_enabled():
        raise HTTPException(status_code=503, detail="S3 storage is not configured")
    _active_booking_or_404(session, payload.booking_id)
    try:
        filename = storage.validate_filename(payload.filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    content_type = storage.normalize_content_type(payload.content_type)
    if not storage.is_allowed_content_type(content_type):
        raise HTTPException(status_code=422, detail=f"Content type not allowed: {content_type}")

    key = storage.make_key(payload.booking_id, filename)
    url, headers = storage.presign_upload(
        key, content_type, payload.size_bytes, payload.booking_id, UPLOAD_URL_TTL
    )
    return PresignResponse(
        key=key,
        upload_url=url,
        expires_in=UPLOAD_URL_TTL,
        max_size_bytes=storage.MAX_UPLOAD_BYTES,
        headers=headers,
    )


# ── Analytics ─────────────────────────────────────────────────────────────────

@router.get("/analytics/funnel")
def funnel_analytics(session: Session = Depends(get_session)):
    total_quotes = session.exec(select(func.count(Quote.id))).one()
    converted = session.exec(
        select(func.count(Quote.id)).where(Quote.converted_to_booking_id != None)  # noqa: E711
    ).one()
    confirmed = session.exec(
        select(func.count(Booking.id)).where(
            Booking.status.in_([BookingStatus.confirmed, BookingStatus.deposit_paid, BookingStatus.completed])
        )
    ).one()
    return {
        "quotes_started": total_quotes,
        "quotes_converted": converted,
        "bookings_confirmed": confirmed,
        "conversion_rate": round(converted / total_quotes * 100, 1) if total_quotes else 0,
    }


@router.get("/analytics/overview")
def overview_analytics(session: Session = Depends(get_session)):
    now = datetime.now(timezone.utc)
    window_end = now + timedelta(days=7)
    # Month boundaries are in the business timezone, compared as naive UTC
    # (how datetimes are stored).
    local_now = now.astimezone(scheduling.BUSINESS_TZ)
    month_start_local = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month_local = (month_start_local + timedelta(days=32)).replace(day=1)
    month_start = scheduling.to_db(month_start_local)
    next_month = scheduling.to_db(next_month_local)

    upcoming = session.exec(
        select(func.count(Booking.id)).where(
            Booking.start_time >= scheduling.to_db(now),
            Booking.start_time < scheduling.to_db(window_end),
            Booking.deleted_at == None,  # noqa: E711
            Booking.status.notin_([BookingStatus.cancelled, BookingStatus.archived]),  # type: ignore[attr-defined]
        )
    ).one()
    pending = session.exec(
        select(func.count(Booking.id)).where(
            Booking.status == BookingStatus.pending_confirmation,
            Booking.deleted_at == None,  # noqa: E711
        )
    ).one()
    revenue = session.exec(
        select(func.sum(Booking.quote_total)).where(
            Booking.start_time >= month_start,
            Booking.start_time < next_month,
            Booking.deleted_at == None,  # noqa: E711
            Booking.status.in_([BookingStatus.confirmed, BookingStatus.deposit_paid, BookingStatus.completed]),  # type: ignore[attr-defined]
        )
    ).one()
    total_clients = session.exec(
        select(func.count(User.id)).where(User.role == "client", User.deleted_at == None)  # noqa: E711
    ).one()

    return {
        "upcoming_shoots_7d": upcoming,
        "pending_confirmations": pending,
        "revenue_this_month": float(revenue or 0),
        "total_clients": total_clients,
    }


# ── Settings ──────────────────────────────────────────────────────────────────


def _upsert_setting(session: Session, key: str, value) -> None:
    row = session.exec(select(Setting).where(Setting.key == key)).first()
    if row:
        row.value = value
        row.updated_at = datetime.now(timezone.utc)
    else:
        row = Setting(key=key, value=value)
    session.add(row)
    session.commit()


@router.get("/settings")
def get_admin_settings(session: Session = Depends(get_session)):
    cal = CalendarService(session)
    email_row = session.exec(select(Setting).where(Setting.key == "notification_email")).first()
    return {
        "google_calendar_connected": cal.is_connected(),
        "calendar_id": None,
        # The schedule CalendarService actually uses for availability
        "business_hours": cal.effective_business_hours_ui(),
        "notification_email": email_row.value if email_row else None,
    }


@router.patch("/settings")
def patch_admin_settings(
    payload: AdminSettingsUpdate,
    session: Session = Depends(get_session),
):
    if payload.business_hours is not None:
        # Canonical stored shape (day 0=Sun..6=Sat, open/close HH:MM, enabled);
        # CalendarService builds availability from it.
        _upsert_setting(session, "business_hours_ui", [d.model_dump() for d in payload.business_hours])
        invalidate_availability_cache()
    if payload.notification_email is not None:
        _upsert_setting(session, "notification_email", payload.notification_email)
    return get_admin_settings(session)


@router.get("/settings/{key}")
def get_setting(key: str, session: Session = Depends(get_session)):
    setting = session.exec(select(Setting).where(Setting.key == key)).first()
    if not setting:
        raise HTTPException(status_code=404, detail="Setting not found")
    return {"key": setting.key, "value": setting.value}


@router.put("/settings/{key}")
def upsert_setting(key: str, payload: dict, session: Session = Depends(get_session)):
    if key == "business_hours_ui":
        try:
            payload = {**payload, "value": validate_business_hours(payload.get("value"))}
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid business hours: {exc}")
    setting = session.exec(select(Setting).where(Setting.key == key)).first()
    if setting:
        setting.value = payload.get("value")
        setting.updated_at = datetime.now(timezone.utc)
    else:
        setting = Setting(key=key, value=payload.get("value"))
    session.add(setting)
    session.commit()
    if key in ("business_hours_ui", "business_hours"):
        invalidate_availability_cache()
    return {"key": setting.key, "value": setting.value}


@router.get("/settings/google-calendar/status")
def calendar_status(session: Session = Depends(get_session)):
    cal = CalendarService(session)
    return {"connected": cal.is_connected()}


@router.post("/settings/google-calendar/connect")
def calendar_connect(
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session),
):
    invalidate_availability_cache()
    cal = CalendarService(session)
    # Pre-fill the Google account chooser with the admin's email so the
    # OAuth flow doesn't default to whatever account is signed in to Chrome.
    url = cal.get_auth_url(login_hint=admin.email or None)
    return {"auth_url": url}


# Callback is registered on the public router (see app/routers/public.py)
# because Google's redirect is a top-level browser navigation with no auth
# token. Security comes from the single-use OAuth code + registered redirect
# URI on the Google side, not from a Bearer token.
