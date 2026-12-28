"""Small reads from the settings table that more than one router needs."""

from sqlmodel import Session, select
from app.models.settings import Setting


def notification_email(session: Session) -> str | None:
    """Where admin emails go, as saved on /admin/settings. None = the default."""
    row = session.exec(select(Setting).where(Setting.key == "notification_email")).first()
    value = row.value if row else None
    return value.strip() or None if isinstance(value, str) else None
