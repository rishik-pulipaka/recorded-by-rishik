import uuid
from pydantic import BaseModel, Field
from app.services.storage import MAX_UPLOAD_BYTES


class PresignRequest(BaseModel):
    booking_id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int = Field(gt=0, le=MAX_UPLOAD_BYTES)


class PresignResponse(BaseModel):
    key: str
    upload_url: str
    expires_in: int
    max_size_bytes: int = MAX_UPLOAD_BYTES
    # Headers the browser must send with the PUT (besides Content-Length).
    headers: dict[str, str] = {}
