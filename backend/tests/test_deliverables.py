"""S3 deliverables: presign, completion, downloads, gallery-link backward compat."""

import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from moto import mock_aws
from sqlmodel import select

from app.config import settings
from app.models.booking import Booking, BookingEvent
from app.models.deliverable import Deliverable
from app.services import storage
from app.services.email import EmailService

BUCKET = "rb-test"
REGION = "us-west-1"


@pytest.fixture()
def s3(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        monkeypatch.setattr(settings, "S3_BUCKET", BUCKET)
        yield client


@pytest.fixture()
def booking(session, users):
    b = Booking(
        client_id=users["client"].id,
        shoot_type="headshots",
        package_id="headshot-basic",
        start_time=datetime(2026, 11, 20, 18, 0),
        end_time=datetime(2026, 11, 20, 18, 30),
        location="Riverside",
    )
    session.add(b)
    session.commit()
    session.refresh(b)
    return b


@pytest.fixture()
def sent_emails(monkeypatch):
    sent = []
    monkeypatch.setattr(
        EmailService, "send_deliverables_ready", lambda self, booking, client, d: sent.append(d.id)
    )
    return sent


def _presign(client, booking, **overrides):
    body = {
        "booking_id": str(booking.id),
        "filename": "IMG 001.jpg",
        "content_type": "image/jpeg",
        "size_bytes": 1234,
        **overrides,
    }
    return client.post("/api/v1/admin/uploads/presign", json=body)


def _upload(s3, booking, size=1234, content_type="image/jpeg", filename="IMG 001.jpg", tag=True):
    key = storage.make_key(booking.id, filename)
    s3.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=b"x" * size,
        ContentType=content_type,
        Metadata={"booking-id": str(booking.id)} if tag else {},
    )
    return key


def _complete(client, booking, key, **overrides):
    body = {
        "key": key,
        "filename": "IMG 001.jpg",
        "content_type": "image/jpeg",
        "size_bytes": 1234,
        **overrides,
    }
    return client.post(f"/api/v1/admin/bookings/{booking.id}/deliverables/complete", json=body)


# ── presign ──────────────────────────────────────────────────────────────────

def test_presign_requires_admin(client, booking):
    assert _presign(client, booking).status_code == 403


def test_presign_requires_configuration(client, as_admin, booking, monkeypatch):
    monkeypatch.setattr(settings, "S3_BUCKET", "")
    assert _presign(client, booking).status_code == 503


def test_presign_requires_booking_id_and_size(client, as_admin, booking, s3):
    resp = client.post(
        "/api/v1/admin/uploads/presign",
        json={"filename": "a.jpg", "content_type": "image/jpeg", "size_bytes": 10},
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/admin/uploads/presign",
        json={"booking_id": str(booking.id), "filename": "a.jpg", "content_type": "image/jpeg"},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("size", [0, -5, storage.MAX_UPLOAD_BYTES + 1])
def test_presign_rejects_bad_sizes(client, as_admin, booking, s3, size):
    assert _presign(client, booking, size_bytes=size).status_code == 422


def test_presign_accepts_max_size(client, as_admin, booking, s3):
    assert _presign(client, booking, size_bytes=storage.MAX_UPLOAD_BYTES).status_code == 200


@pytest.mark.parametrize("ct", ["text/html", "application/x-sh", "application/octet-stream", "image", ""])
def test_presign_rejects_disallowed_content_types(client, as_admin, booking, s3, ct):
    assert _presign(client, booking, content_type=ct).status_code == 422


@pytest.mark.parametrize(
    "ct", ["image/png", "video/mp4", "application/zip", "application/x-zip-compressed", "application/pdf", "IMAGE/JPEG; charset=x"]
)
def test_presign_allows_media_types(client, as_admin, booking, s3, ct):
    assert _presign(client, booking, content_type=ct).status_code == 200


@pytest.mark.parametrize("name", ["", "   ", "../evil.jpg", "a/b.jpg", "a\\b.jpg", "x" * 300, "bad\x00.jpg"])
def test_presign_rejects_bad_filenames(client, as_admin, booking, s3, name):
    assert _presign(client, booking, filename=name).status_code == 422


def test_presign_unknown_or_deleted_booking_404(client, session, as_admin, booking, s3):
    assert _presign(client, booking, booking_id=str(uuid.uuid4())).status_code == 404
    booking.deleted_at = datetime.now(timezone.utc)
    session.add(booking)
    session.commit()
    assert _presign(client, booking).status_code == 404


def test_presign_binds_key_type_length_and_booking(client, as_admin, booking, s3):
    resp = _presign(client, booking)
    assert resp.status_code == 200
    body = resp.json()
    assert body["key"].startswith(f"deliverables/{booking.id}/")
    assert body["key"].endswith("/IMG_001.jpg")  # filename sanitized
    assert storage.key_belongs_to_booking(body["key"], booking.id)
    assert BUCKET in body["upload_url"]
    assert body["expires_in"] == 900
    assert body["headers"]["Content-Type"] == "image/jpeg"
    assert body["headers"]["x-amz-meta-booking-id"] == str(booking.id)
    signed = parse_qs(urlparse(body["upload_url"]).query)["X-Amz-SignedHeaders"][0].split(";")
    assert {"content-length", "content-type", "x-amz-meta-booking-id"} <= set(signed)


# ── completion ───────────────────────────────────────────────────────────────

def test_complete_records_s3_deliverable(client, session, as_admin, booking, s3, sent_emails):
    key = _upload(s3, booking)
    resp = _complete(client, booking, key, notes="Enjoy!")
    assert resp.status_code == 201
    body = resp.json()
    assert body["has_s3_download"] is True
    assert body["original_filename"] == "IMG 001.jpg"
    assert body["content_type"] == "image/jpeg"
    assert body["size_bytes"] == 1234
    assert body["gallery_url"] is None
    assert body["notes"] == "Enjoy!"
    assert "s3_key" not in body and key not in resp.text  # raw key never exposed

    row = session.exec(select(Deliverable)).one()
    assert row.s3_key == key
    events = session.exec(select(BookingEvent).where(BookingEvent.booking_id == booking.id)).all()
    assert [e.event_type for e in events] == ["deliverable_uploaded"]
    assert events[0].payload["kind"] == "s3"
    assert key not in str(events[0].payload)  # events are client-visible
    assert sent_emails == [row.id]


def test_complete_requires_configuration(client, as_admin, booking, monkeypatch):
    monkeypatch.setattr(settings, "S3_BUCKET", "")
    key = storage.make_key(booking.id, "a.jpg")
    assert _complete(client, booking, key).status_code == 503


def test_complete_rejects_foreign_or_malformed_keys(client, as_admin, booking, s3):
    other = storage.make_key(uuid.uuid4(), "a.jpg")
    assert _complete(client, booking, other).status_code == 422
    for bad in ["deliverables/x.jpg", f"deliverables/{booking.id}/../x.jpg", f"{booking.id}/a/b.jpg", ""]:
        assert _complete(client, booking, bad).status_code == 422


def test_complete_rejects_missing_object(client, session, as_admin, booking, s3):
    key = storage.make_key(booking.id, "IMG 001.jpg")
    assert _complete(client, booking, key).status_code == 404
    assert session.exec(select(Deliverable)).all() == []


def test_complete_rejects_mismatches(client, session, as_admin, booking, s3, sent_emails):
    key = _upload(s3, booking)
    assert _complete(client, booking, key, size_bytes=999).status_code == 409
    assert _complete(client, booking, key, content_type="image/png").status_code == 409
    untagged = _upload(s3, booking, tag=False)
    assert _complete(client, booking, untagged).status_code == 409
    wrong_tag = storage.make_key(booking.id, "IMG 001.jpg")
    s3.put_object(Bucket=BUCKET, Key=wrong_tag, Body=b"x" * 1234, ContentType="image/jpeg",
                  Metadata={"booking-id": str(uuid.uuid4())})
    assert _complete(client, booking, wrong_tag).status_code == 409
    assert session.exec(select(Deliverable)).all() == []
    assert session.exec(select(BookingEvent)).all() == []
    assert sent_emails == []


def test_complete_validates_declared_metadata(client, as_admin, booking, s3):
    key = _upload(s3, booking)
    assert _complete(client, booking, key, content_type="text/html").status_code == 422
    assert _complete(client, booking, key, size_bytes=0).status_code == 422
    assert _complete(client, booking, key, filename="../x").status_code == 422


def test_complete_unknown_booking_404(client, as_admin, s3, booking):
    key = _upload(s3, booking)
    resp = client.post(
        f"/api/v1/admin/bookings/{uuid.uuid4()}/deliverables/complete",
        json={"key": key, "filename": "a.jpg", "content_type": "image/jpeg", "size_bytes": 1234},
    )
    assert resp.status_code == 404


def test_complete_is_idempotent_and_replace_is_audited(client, session, as_admin, booking, s3, sent_emails):
    key = _upload(s3, booking)
    assert _complete(client, booking, key).status_code == 201
    again = _complete(client, booking, key)
    assert again.status_code == 200
    assert len(session.exec(select(Deliverable)).all()) == 1
    assert len(session.exec(select(BookingEvent)).all()) == 1
    assert len(sent_emails) == 1

    second_key = _upload(s3, booking, size=500, filename="final.zip", content_type="application/zip")
    resp = _complete(client, booking, second_key, filename="final.zip", content_type="application/zip", size_bytes=500)
    assert resp.status_code == 201
    assert resp.json()["original_filename"] == "final.zip"
    assert len(session.exec(select(Deliverable)).all()) == 1
    events = session.exec(select(BookingEvent).order_by(BookingEvent.created_at)).all()
    assert [e.payload["replaced"] for e in events] == [False, True]
    assert len(sent_emails) == 2


def test_complete_email_failure_does_not_fail_request(client, session, as_admin, booking, s3, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("resend down")

    monkeypatch.setattr(EmailService, "send_deliverables_ready", boom)
    key = _upload(s3, booking)
    assert _complete(client, booking, key).status_code == 201
    assert session.exec(select(Deliverable)).one().s3_key == key


# ── gallery link (original endpoint) ─────────────────────────────────────────

def _gallery(client, booking, url="https://photos.example.com/g/1", **extra):
    return client.post(
        f"/api/v1/admin/bookings/{booking.id}/deliverables", json={"gallery_url": url, **extra}
    )


def test_gallery_attach_then_replace_upserts(client, session, as_admin, booking, sent_emails):
    assert _gallery(client, booking, notes="first").status_code == 201
    resp = _gallery(client, booking, url="http://photos.example.com/g/2")
    assert resp.status_code == 201
    assert resp.json()["gallery_url"] == "http://photos.example.com/g/2"
    assert resp.json()["notes"] == "first"  # notes untouched when not supplied
    rows = session.exec(select(Deliverable)).all()
    assert len(rows) == 1
    events = session.exec(select(BookingEvent).order_by(BookingEvent.created_at)).all()
    assert [(e.event_type, e.payload["replaced"]) for e in events] == [
        ("deliverable_uploaded", False),
        ("deliverable_uploaded", True),
    ]
    assert len(sent_emails) == 2


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://x.example.com/a", "not a url", "https://", "", "data:text/html,hi"])
def test_gallery_rejects_non_http_urls(client, as_admin, booking, url):
    assert _gallery(client, booking, url=url).status_code == 422


def test_gallery_preserves_s3_file_and_s3_preserves_gallery(client, session, as_admin, booking, s3):
    key = _upload(s3, booking)
    assert _complete(client, booking, key).status_code == 201
    resp = _gallery(client, booking)
    body = resp.json()
    assert body["has_s3_download"] is True and body["size_bytes"] == 1234
    assert body["gallery_url"] == "https://photos.example.com/g/1"
    key2 = _upload(s3, booking, size=7, filename="b.jpg")
    body = _complete(client, booking, key2, filename="b.jpg", size_bytes=7).json()
    assert body["gallery_url"] == "https://photos.example.com/g/1"
    assert body["original_filename"] == "b.jpg"


def test_gallery_deleted_booking_404(client, session, as_admin, booking):
    booking.deleted_at = datetime.now(timezone.utc)
    session.add(booking)
    session.commit()
    assert _gallery(client, booking).status_code == 404


def test_gallery_only_rows_remain_readable(client, session, booking):
    session.add(Deliverable(booking_id=booking.id, gallery_url="https://old.example.com/g"))
    session.commit()
    body = client.get(f"/api/v1/bookings/{booking.id}/deliverables").json()
    assert body["gallery_url"] == "https://old.example.com/g"
    assert body["has_s3_download"] is False
    detail = client.get(f"/api/v1/bookings/{booking.id}").json()
    assert detail["deliverable"]["gallery_url"] == "https://old.example.com/g"
    assert detail["deliverable"]["has_s3_download"] is False


# ── downloads ────────────────────────────────────────────────────────────────

def test_owner_and_admin_download(client, session, auth_state, users, booking, s3):
    key = _upload(s3, booking)
    auth_state["user"] = users["admin"]
    assert _complete(client, booking, key).status_code == 201

    auth_state["user"] = users["client"]
    resp = client.get(f"/api/v1/bookings/{booking.id}/deliverables/download")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"download_url", "expires_in", "filename", "content_type", "size_bytes"}
    assert body["filename"] == "IMG 001.jpg"
    assert body["content_type"] == "image/jpeg"
    assert body["size_bytes"] == 1234
    assert body["expires_in"] == 3600
    query = parse_qs(urlparse(body["download_url"]).query)
    assert "attachment" in query["response-content-disposition"][0]
    assert "IMG 001.jpg" in query["response-content-disposition"][0]
    assert key in body["download_url"]

    auth_state["user"] = users["admin"]
    admin_resp = client.get(f"/api/v1/admin/bookings/{booking.id}/deliverables/download")
    assert admin_resp.status_code == 200
    assert admin_resp.json()["filename"] == "IMG 001.jpg"


def test_non_owner_cannot_download(client, auth_state, users, booking, s3):
    key = _upload(s3, booking)
    auth_state["user"] = users["admin"]
    _complete(client, booking, key)
    auth_state["user"] = users["other"]
    assert client.get(f"/api/v1/bookings/{booking.id}/deliverables/download").status_code == 403
    assert client.get(f"/api/v1/admin/bookings/{booking.id}/deliverables/download").status_code == 403


def test_download_404_without_s3_file(client, session, auth_state, users, booking, s3):
    assert client.get(f"/api/v1/bookings/{booking.id}/deliverables/download").status_code == 404
    session.add(Deliverable(booking_id=booking.id, gallery_url="https://old.example.com/g"))
    session.commit()
    assert client.get(f"/api/v1/bookings/{booking.id}/deliverables/download").status_code == 404
    auth_state["user"] = users["admin"]
    assert client.get(f"/api/v1/admin/bookings/{booking.id}/deliverables/download").status_code == 404
    assert client.get(f"/api/v1/admin/bookings/{uuid.uuid4()}/deliverables/download").status_code == 404


def test_download_404_when_object_missing_and_503_when_unconfigured(
    client, session, booking, s3, monkeypatch
):
    session.add(Deliverable(
        booking_id=booking.id, s3_key=storage.make_key(booking.id, "gone.jpg"),
        original_filename="gone.jpg", content_type="image/jpeg", size_bytes=3,
    ))
    session.commit()
    assert client.get(f"/api/v1/bookings/{booking.id}/deliverables/download").status_code == 404
    monkeypatch.setattr(settings, "S3_BUCKET", "")
    assert client.get(f"/api/v1/bookings/{booking.id}/deliverables/download").status_code == 503


# ── storage service ──────────────────────────────────────────────────────────

def test_storage_key_validation():
    b = uuid.uuid4()
    key = storage.make_key(b, "My Photo (1).JPG")
    assert key.endswith("/My_Photo__1_.JPG")
    assert storage.key_belongs_to_booking(key, b)
    assert not storage.key_belongs_to_booking(key, uuid.uuid4())
    assert not storage.key_belongs_to_booking(key + "/extra", b)


def test_presign_download_roundtrip(s3):
    s3.put_object(Bucket=BUCKET, Key="deliverables/x/y/a.jpg", Body=b"bytes", ContentType="image/jpeg")
    url = storage.presign_download("deliverables/x/y/a.jpg", "a.jpg", "image/jpeg")
    assert BUCKET in url and "deliverables/x/y/a.jpg" in url
    # the legacy single-argument form still works
    assert "X-Amz-Signature" in storage.presign_download("deliverables/x/y/a.jpg")
