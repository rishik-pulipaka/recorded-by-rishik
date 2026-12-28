"""S3 storage for deliverable assets (client galleries, originals).

Active only when S3_BUCKET is configured. Credentials and region come
from the standard AWS env chain (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,
AWS_DEFAULT_REGION), which is how the hosting environment is configured.

Uploads/downloads go through presigned URLs, so file bytes never pass
through this API: the admin PUTs straight to S3 and the client later GETs
via a short-lived signed URL. Presigned PUTs are bound to the declared
Content-Type, Content-Length and a booking-id metadata header, and the
upload is only recorded after head_object confirms what actually landed.

Object keys are always deliverables/{booking_id}/{uuid}/{safe_filename}.
"""

import re
import uuid
from typing import Any
from urllib.parse import quote

from app.config import settings

KEY_PREFIX = "deliverables"
MAX_UPLOAD_BYTES = 2 * 1024 ** 3  # 2 GB
MAX_FILENAME_LENGTH = 255
BOOKING_ID_METADATA = "booking-id"

ALLOWED_CONTENT_TYPES = frozenset({
    "application/zip",
    "application/x-zip-compressed",
    "application/pdf",
})
ALLOWED_CONTENT_TYPE_PREFIXES = ("image/", "video/")

_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_KEY_RE = re.compile(
    r"^deliverables/(?P<booking>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"/(?P<upload>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"/(?P<name>[A-Za-z0-9._-]{1,255})$"
)


class StorageError(Exception):
    """Unexpected S3 failure (not a clean 'object missing')."""


class ObjectNotFound(StorageError):
    pass


def s3_enabled() -> bool:
    return bool(settings.S3_BUCKET)


def _client():
    import boto3
    from botocore.config import Config

    # SigV4 is required for the signed Content-Length / metadata headers
    # to be enforced by S3 on presigned PUTs.
    return boto3.client("s3", config=Config(signature_version="s3v4"))


# ── Validation helpers ───────────────────────────────────────────────────────

def normalize_content_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def is_allowed_content_type(content_type: str) -> bool:
    ct = normalize_content_type(content_type)
    if not _MIME_RE.match(ct):
        return False
    return ct in ALLOWED_CONTENT_TYPES or ct.startswith(ALLOWED_CONTENT_TYPE_PREFIXES)


def validate_filename(filename: str) -> str:
    """Return the trimmed filename or raise ValueError."""
    name = filename.strip()
    if not name:
        raise ValueError("filename is required")
    if len(name) > MAX_FILENAME_LENGTH:
        raise ValueError(f"filename must be at most {MAX_FILENAME_LENGTH} characters")
    if any(ch in name for ch in "/\\") or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("filename must not contain path separators or control characters")
    return name


def safe_filename(filename: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename).strip("._") or "file"
    return safe[:MAX_FILENAME_LENGTH]


def key_prefix(booking_id: uuid.UUID | str) -> str:
    return f"{KEY_PREFIX}/{booking_id}/"


def make_key(booking_id: uuid.UUID | str, filename: str) -> str:
    return f"{key_prefix(booking_id)}{uuid.uuid4()}/{safe_filename(filename)}"


def key_belongs_to_booking(key: str, booking_id: uuid.UUID | str) -> bool:
    match = _KEY_RE.match(key)
    return bool(match) and match.group("booking") == str(booking_id).lower()


# ── S3 operations ────────────────────────────────────────────────────────────

def presign_upload(
    key: str,
    content_type: str,
    size_bytes: int,
    booking_id: uuid.UUID | str,
    expires_seconds: int = 900,
) -> tuple[str, dict[str, str]]:
    """Presigned PUT bound to type, length and booking metadata.

    Returns (url, headers) — the uploader must send exactly these headers
    (plus the Content-Length its body implies) or S3 rejects the request.
    """
    content_type = normalize_content_type(content_type)
    metadata = {BOOKING_ID_METADATA: str(booking_id)}
    url = _client().generate_presigned_url(
        "put_object",
        Params={
            "Bucket": settings.S3_BUCKET,
            "Key": key,
            "ContentType": content_type,
            "ContentLength": size_bytes,
            "Metadata": metadata,
        },
        ExpiresIn=expires_seconds,
    )
    headers = {"Content-Type": content_type}
    headers.update({f"x-amz-meta-{k}": v for k, v in metadata.items()})
    return url, headers


def head_object(key: str) -> dict[str, Any]:
    """Return {size_bytes, content_type, metadata}; raises ObjectNotFound."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        resp = _client().head_object(Bucket=settings.S3_BUCKET, Key=key)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            raise ObjectNotFound(key) from exc
        raise StorageError(code or "storage error") from exc
    except BotoCoreError as exc:
        raise StorageError(str(exc)) from exc
    return {
        "size_bytes": int(resp.get("ContentLength", 0)),
        "content_type": normalize_content_type(resp.get("ContentType", "")),
        "metadata": {k.lower(): v for k, v in (resp.get("Metadata") or {}).items()},
    }


def _content_disposition(filename: str) -> str:
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", filename) or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


def presign_download(
    key: str,
    filename: str | None = None,
    content_type: str | None = None,
    expires_seconds: int = 3600,
) -> str:
    params: dict[str, Any] = {"Bucket": settings.S3_BUCKET, "Key": key}
    if filename:
        params["ResponseContentDisposition"] = _content_disposition(filename)
    if content_type:
        params["ResponseContentType"] = content_type
    return _client().generate_presigned_url("get_object", Params=params, ExpiresIn=expires_seconds)
