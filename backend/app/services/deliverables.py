"""Shared download-link logic for the client and admin deliverable endpoints."""

from fastapi import HTTPException

from app.models.deliverable import Deliverable
from app.schemas.booking import DeliverableDownload
from app.services import storage

DOWNLOAD_URL_TTL = 3600


def build_download(deliverable: Deliverable | None) -> DeliverableDownload:
    """Presigned GET for the deliverable's S3 file (bytes bypass this API).

    404: no deliverable, no S3 file attached, or the object is gone from the
    bucket. 503: S3 is not configured.
    """
    if deliverable is None or not deliverable.s3_key:
        raise HTTPException(status_code=404, detail="No downloadable file for this booking")
    if not storage.s3_enabled():
        raise HTTPException(status_code=503, detail="S3 storage is not configured")
    try:
        info = storage.head_object(deliverable.s3_key)
    except storage.ObjectNotFound:
        raise HTTPException(status_code=404, detail="Deliverable file not found in storage")
    except storage.StorageError:
        raise HTTPException(status_code=502, detail="Storage backend error")

    filename = deliverable.original_filename or deliverable.s3_key.rsplit("/", 1)[-1]
    content_type = deliverable.content_type or info["content_type"] or None
    url = storage.presign_download(deliverable.s3_key, filename, content_type, DOWNLOAD_URL_TTL)
    return DeliverableDownload(
        download_url=url,
        expires_in=DOWNLOAD_URL_TTL,
        filename=filename,
        content_type=content_type,
        size_bytes=deliverable.size_bytes if deliverable.size_bytes is not None else info["size_bytes"],
    )
