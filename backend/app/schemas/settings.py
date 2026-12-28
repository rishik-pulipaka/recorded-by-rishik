import re
from pydantic import BaseModel, field_validator, model_validator

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class BusinessHoursDay(BaseModel):
    """One weekday of business hours, in the shape the admin settings UI uses.

    day: 0=Sunday .. 6=Saturday. Times are Pacific wall-clock "HH:MM".
    """
    day: int
    open: str
    close: str
    enabled: bool

    @field_validator("day")
    @classmethod
    def _day_range(cls, v: int) -> int:
        if not 0 <= v <= 6:
            raise ValueError("day must be 0 (Sunday) through 6 (Saturday)")
        return v

    @field_validator("open", "close")
    @classmethod
    def _time_format(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError("time must be HH:MM (24-hour)")
        return v

    @model_validator(mode="after")
    def _open_before_close(self):
        if self.enabled and self.open >= self.close:
            raise ValueError("open must be earlier than close")
        return self


def validate_business_hours(value: list) -> list[dict]:
    """Validate a business_hours_ui payload; returns normalized dicts."""
    days = [BusinessHoursDay.model_validate(item) for item in value]
    seen = [d.day for d in days]
    if len(seen) != len(set(seen)):
        raise ValueError("each day may appear only once")
    return [d.model_dump() for d in days]


class AdminSettingsUpdate(BaseModel):
    business_hours: list[BusinessHoursDay] | None = None
    notification_email: str | None = None

    @field_validator("business_hours")
    @classmethod
    def _unique_days(cls, v):
        if v is not None:
            days = [d.day for d in v]
            if len(days) != len(set(days)):
                raise ValueError("each day may appear only once")
        return v
