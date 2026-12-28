"""Transactional email via Resend.

All templates are plain-text + simple HTML for reliability.
Swap for React Email templates in Phase 6 polish pass.
"""

import html
import logging
from typing import Any
import resend
from app.config import settings, frontend_origin
from app.services.scheduling import BUSINESS_TZ, as_utc

logger = logging.getLogger(__name__)


def _client() -> None:
    resend.api_key = settings.RESEND_API_KEY


DEFAULT_ADMIN_EMAIL = "recordedbyrishik@gmail.com"


def _when(dt: Any) -> str:
    """'Friday, January 15, 2027 at 9:00 AM Pacific Time' for a stored UTC time."""
    local = as_utc(dt).astimezone(BUSINESS_TZ)
    hour = local.strftime("%I:%M %p").lstrip("0")
    return f"{local.strftime('%A, %B')} {local.day}, {local.year} at {hour} Pacific Time"


def _e(value: Any) -> str:
    """Escape anything a visitor typed before it goes into an HTML email."""
    return html.escape(str(value or ""))


def _group_line(booking: Any) -> str:
    size = getattr(booking, "group_size", None)
    return f"<p><strong>People:</strong> {size}</p>" if size else ""


def safely(send: Any, *args: Any) -> bool:
    """Run one email send. A failure is logged (and reaches Sentry), never raised,
    so one bad email cannot stop the next one or the booking itself."""
    try:
        send(*args)
        return True
    except Exception:
        logger.exception("Email failed: %s", getattr(send, "__name__", send))
        return False


class EmailService:
    def __init__(self, admin_email: str | None = None) -> None:
        _client()
        self.admin_email = admin_email or DEFAULT_ADMIN_EMAIL

    def _send(self, *, to: str | list[str], subject: str, html: str, reply_to: str | None = None) -> None:
        if not settings.RESEND_API_KEY:
            return
        resend.Emails.send({
            "from": settings.EMAIL_FROM,
            "to": to if isinstance(to, list) else [to],
            # Clients are told to reply, so replies must reach a real inbox.
            "reply_to": reply_to or self.admin_email,
            "subject": " ".join(subject.split()),
            "html": html,
        })

    def send_booking_received_admin(self, booking: Any, client: Any) -> None:
        self._send(
            to=self.admin_email,
            reply_to=client.email,
            subject=f"New booking request: {client.name}",
            html=f"""
            <h2>New Booking Request</h2>
            <p><strong>Client:</strong> {_e(client.name)} ({_e(client.email)})</p>
            <p><strong>Shoot type:</strong> {_e(booking.shoot_type)}</p>
            <p><strong>Date/Time:</strong> {_when(booking.start_time)}</p>
            {_group_line(booking)}
            <p><strong>Location:</strong> {_e(booking.location)}</p>
            <p><strong>Estimated Total:</strong> ${booking.quote_total}</p>
            <p><strong>Notes:</strong> {_e(booking.special_notes) or 'None'}</p>
            <hr>
            <p>Log in to your dashboard to confirm or contact the client.</p>
            """,
        )

    def send_booking_confirmation_client(self, booking: Any, client: Any) -> None:
        self._send(
            to=client.email,
            subject="Your booking request was received | Recorded by Rishik",
            html=f"""
            <h2>Hi {_e(client.name)},</h2>
            <p>Thank you for your booking request! Here's a summary:</p>
            <ul>
                <li><strong>Session type:</strong> {_e(booking.shoot_type)}</li>
                <li><strong>Date/Time:</strong> {_when(booking.start_time)}</li>
                <li><strong>Location:</strong> {_e(booking.location)}</li>
                <li><strong>Estimated Total:</strong> ${booking.quote_total}</li>
            </ul>
            <p>I'll confirm your booking within 24 hours. If you have any questions, reply to this email.</p>
            <p>Rishik</p>
            """,
        )

    def send_booking_confirmed_client(self, booking: Any, client: Any) -> None:
        self._send(
            to=client.email,
            subject="Your shoot is confirmed! | Recorded by Rishik",
            html=f"""
            <h2>You're all set, {_e(client.name)}!</h2>
            <p>Your photography session has been confirmed:</p>
            <ul>
                <li><strong>Date/Time:</strong> {_when(booking.start_time)}</li>
                <li><strong>Location:</strong> {_e(booking.location)}</li>
            </ul>
            <p>Looking forward to working with you!</p>
            <p>Rishik</p>
            """,
        )

    def send_reminder(self, booking: Any, client: Any) -> None:
        self._send(
            to=[client.email, self.admin_email],
            subject=f"Reminder: your shoot is tomorrow, {client.name}",
            html=f"""
            <h2>Your shoot is tomorrow!</h2>
            <p>Hi {_e(client.name)}, just a reminder that your session is coming up:</p>
            <ul>
                <li><strong>Date/Time:</strong> {_when(booking.start_time)}</li>
                <li><strong>Location:</strong> {_e(booking.location)}</li>
            </ul>
            <p>See you then!</p>
            <p>Rishik</p>
            """,
        )

    def send_deliverables_ready(self, booking: Any, client: Any, deliverable: Any) -> None:
        self._send(
            to=client.email,
            subject="Your photos are ready! | Recorded by Rishik",
            html=f"""
            <h2>Your photos are ready, {_e(client.name)}!</h2>
            <p>Your edited photos from your {_e(booking.shoot_type)} session are now available:</p>
            <p><a href="{deliverable.gallery_url or f'{frontend_origin()}/dashboard/bookings/{booking.id}'}" style="
                background:#3D3D3D;color:white;padding:12px 24px;
                text-decoration:none;border-radius:6px;display:inline-block;
            ">View Your Gallery</a></p>
            {f'<p><em>{_e(deliverable.notes)}</em></p>' if deliverable.notes else ''}
            <p>It was a pleasure working with you!</p>
            <p>Rishik</p>
            """,
        )

    def send_booking_cancelled(self, booking: Any, client: Any) -> None:
        self._send(
            to=client.email,
            subject="Booking cancelled | Recorded by Rishik",
            html=f"""
            <h2>Booking Cancelled</h2>
            <p>Hi {_e(client.name)}, your booking for {_when(booking.start_time)} has been cancelled.</p>
            <p>If this was a mistake, reply to this email and I'll help you reschedule.</p>
            <p>Rishik</p>
            """,
        )

    def send_contact_form(self, payload: Any) -> None:
        self._send(
            to=self.admin_email,
            reply_to=str(payload.email),
            subject=f"New inquiry: {payload.subject} ({payload.name})",
            html=f"""
<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#0a0a0a;font-family:'Helvetica Neue',Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#0a0a0a;padding:40px 20px;">
    <tr><td align="center">
      <table width="560" cellpadding="0" cellspacing="0" style="background:#141414;border:1px solid #2a2a2a;border-radius:12px;overflow:hidden;">
        <!-- Header -->
        <tr>
          <td style="padding:32px 40px 24px;border-bottom:1px solid #2a2a2a;">
            <p style="margin:0 0 4px;font-size:10px;letter-spacing:5px;color:#666;text-transform:uppercase;">Recorded by Rishik</p>
            <h1 style="margin:0;font-size:22px;font-weight:700;color:#fff;">New Inquiry</h1>
          </td>
        </tr>
        <!-- Sender info -->
        <tr>
          <td style="padding:28px 40px 0;">
            <table width="100%" cellpadding="0" cellspacing="0">
              <tr>
                <td style="padding-bottom:16px;border-bottom:1px solid #222;">
                  <p style="margin:0 0 2px;font-size:10px;letter-spacing:3px;color:#555;text-transform:uppercase;">From</p>
                  <p style="margin:0;font-size:16px;color:#fff;font-weight:600;">{_e(payload.name)}</p>
                  <p style="margin:4px 0 0;font-size:13px;color:#888;">{_e(payload.email)}{f" &nbsp;·&nbsp; {_e(payload.phone)}" if payload.phone else ""}</p>
                </td>
              </tr>
              <tr>
                <td style="padding:16px 0;border-bottom:1px solid #222;">
                  <p style="margin:0 0 2px;font-size:10px;letter-spacing:3px;color:#555;text-transform:uppercase;">Subject</p>
                  <p style="margin:0;font-size:15px;color:#fff;">{_e(payload.subject)}</p>
                </td>
              </tr>
              <tr>
                <td style="padding:20px 0 28px;">
                  <p style="margin:0 0 10px;font-size:10px;letter-spacing:3px;color:#555;text-transform:uppercase;">Message</p>
                  <p style="margin:0;font-size:14px;color:#ccc;line-height:1.7;white-space:pre-wrap;">{_e(payload.message)}</p>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <!-- Reply CTA -->
        <tr>
          <td style="padding:0 40px 32px;">
            <a href="mailto:{_e(payload.email)}" style="display:inline-block;padding:12px 24px;background:#fff;color:#000;font-size:12px;font-weight:700;letter-spacing:2px;text-decoration:none;border-radius:8px;text-transform:uppercase;">
              Reply to {_e((payload.name.split() or ['them'])[0])}
            </a>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>
            """,
        )
