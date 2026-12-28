import uuid
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from app.models.booking import BookingStatus


class BookingCreate(BaseModel):
    """Submitted by a client from the booking form."""
    # UUID of a persisted quote (POST /quotes) or null. Anything else is rejected.
    quote_id: str | None = None
    shoot_type: str
    # Pricing rule UUID or slug
    package_id: str
    addon_ids: list[str] = []
    start_time: datetime
    end_time: datetime
    location: str
    # Required for per-person packages, ignored for the rest
    group_size: int | None = Field(default=None, ge=1)
    special_notes: str | None = None
    # Contact info (used to find/create the client user)
    name: str
    email: EmailStr
    phone: str


class BookingRead(BaseModel):
    id: uuid.UUID
    client_id: uuid.UUID
    shoot_type: str
    package_id: str
    start_time: datetime
    end_time: datetime
    location: str
    group_size: int | None = None
    special_notes: str | None
    status: BookingStatus
    quote_total: Decimal
    deposit_amount: Decimal
    balance_paid: bool
    calendar_event_id: str | None
    internal_notes: str | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class BookingAdminUpdate(BaseModel):
    status: BookingStatus | None = None
    internal_notes: str | None = None
    deposit_amount: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    balance_paid: bool | None = None


class BookingEventRead(BaseModel):
    id: uuid.UUID
    booking_id: uuid.UUID
    event_type: str
    payload: dict | None
    created_by: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}


class MessageCreate(BaseModel):
    body: str


class MessageRead(BaseModel):
    id: uuid.UUID
    booking_id: uuid.UUID
    sender_id: uuid.UUID
    body: str
    read_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


MAX_GALLERY_URL_LENGTH = 2048


class DeliverableCreate(BaseModel):
    gallery_url: str
    notes: str | None = None

    @field_validator("gallery_url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        url = v.strip()
        parts = urlsplit(url)
        if len(url) > MAX_GALLERY_URL_LENGTH or parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("gallery_url must be an http(s) URL")
        return url


class DeliverableComplete(BaseModel):
    """Admin confirms a presigned upload finished (see /uploads/presign)."""
    key: str
    filename: str
    content_type: str
    size_bytes: int = Field(gt=0)
    notes: str | None = None


class DeliverableRead(BaseModel):
    id: uuid.UUID
    booking_id: uuid.UUID
    gallery_url: str | None = None
    notes: str | None
    delivered_at: datetime
    original_filename: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    # True when an S3 file is attached (use the .../deliverables/download
    # endpoint). The raw S3 key is never exposed.
    has_s3_download: bool = False

    model_config = {"from_attributes": True}

    @model_validator(mode="before")
    @classmethod
    def _derive_has_download(cls, data):
        if isinstance(data, dict):
            return {**data, "has_s3_download": bool(data.get("has_s3_download") or data.get("s3_key"))}
        if hasattr(data, "s3_key"):
            return {
                "id": data.id,
                "booking_id": data.booking_id,
                "gallery_url": data.gallery_url,
                "notes": data.notes,
                "delivered_at": data.delivered_at,
                "original_filename": data.original_filename,
                "content_type": data.content_type,
                "size_bytes": data.size_bytes,
                "has_s3_download": bool(data.s3_key),
            }
        return data


class DeliverableDownload(BaseModel):
    download_url: str
    expires_in: int
    filename: str
    content_type: str | None
    size_bytes: int | None


# ── Enriched detail types (used by GET /admin/bookings/{id}) ──────────────────

class ClientSummary(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    phone: str | None


class AddonSummary(BaseModel):
    name: str
    price: float


class MessageDetailRead(BaseModel):
    id: uuid.UUID
    sender_name: str
    body: str
    created_at: datetime
    is_admin: bool


class BookingDetailRead(BookingRead):
    client: ClientSummary
    addons: list[AddonSummary]
    messages: list[MessageDetailRead]
    events: list[BookingEventRead]
    deliverable: DeliverableRead | None


# ── Other public-facing schemas ───────────────────────────────────────────────

class ContactFormSubmission(BaseModel):
    name: str
    email: EmailStr
    phone: str | None = None
    subject: str
    message: str


class RescheduleRequest(BaseModel):
    proposed_start: datetime
    proposed_end: datetime
    reason: str | None = None
