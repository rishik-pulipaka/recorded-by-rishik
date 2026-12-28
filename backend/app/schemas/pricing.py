import re
import uuid
from decimal import Decimal
from typing import Any
from pydantic import BaseModel, field_validator
from app.models.pricing import RuleType

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


def _validate_slug(value: str | None) -> str | None:
    if value is None:
        return None
    slug = value.strip().lower()
    if not _SLUG_RE.match(slug):
        raise ValueError(
            "slug must be 1-63 chars of lowercase letters, digits, '-' or '_', starting with a letter or digit"
        )
    return slug


class PricingRuleRead(BaseModel):
    id: uuid.UUID
    rule_type: RuleType
    slug: str | None = None
    name: str
    description: str | None
    base_price: Decimal
    unit: str
    active: bool
    sort_order: int
    meta: Any | None

    model_config = {"from_attributes": True}


class PricingRuleCreate(BaseModel):
    rule_type: RuleType
    slug: str | None = None
    name: str
    description: str | None = None
    base_price: Decimal
    unit: str = "flat"
    sort_order: int = 0
    meta: Any | None = None

    _check_slug = field_validator("slug")(_validate_slug)


class PricingRuleUpdate(BaseModel):
    slug: str | None = None
    name: str | None = None
    description: str | None = None
    base_price: Decimal | None = None
    unit: str | None = None
    active: bool | None = None
    sort_order: int | None = None
    meta: Any | None = None

    _check_slug = field_validator("slug")(_validate_slug)
