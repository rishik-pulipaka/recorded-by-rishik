import uuid
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import BigInteger, Column
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Deliverable(SQLModel, table=True):
    """The single delivery record for a booking.

    A deliverable can carry an external gallery link (gallery_url), an
    S3-hosted file (s3_key + metadata), or both. Rows created before S3
    support only have gallery_url.
    """
    __tablename__ = "deliverables"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    booking_id: uuid.UUID = Field(foreign_key="bookings.id", unique=True, index=True)
    gallery_url: Optional[str] = Field(default=None)
    # Object key in the deliverables bucket; never exposed to API clients.
    s3_key: Optional[str] = Field(default=None, unique=True, index=True)
    original_filename: Optional[str] = Field(default=None)
    content_type: Optional[str] = Field(default=None)
    size_bytes: Optional[int] = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    notes: Optional[str] = Field(default=None)
    delivered_at: datetime = Field(default_factory=_utcnow)
