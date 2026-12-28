"""Quote engine: prices a booking selection from the pricing_rules table.

The database is the single source of truth. Rules are referenced by UUID or
slug, validated (exists, active, right rule type, package belongs to the
shoot type, no duplicate add-ons), and all money is quantized to cents.
Failures raise PricingValidationError, which routers map to 4xx responses.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable
from sqlmodel import Session, select
from app.models.pricing import PricingRule, RuleType
from app.schemas.quote import QuoteLineItem, QuoteRequest, QuoteResponse

CENT = Decimal("0.01")
MAX_GROUP_SIZE = 100
QUOTE_TTL = timedelta(hours=24)


class PricingValidationError(Exception):
    """A pricing selection is invalid. `status_code` is the HTTP mapping."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def normalize_shoot_type(value: str | None) -> str:
    """'Group Headshots' / 'group-headshots' / 'group_headshots' -> 'group_headshots'."""
    return (value or "").strip().lower().replace(" ", "_").replace("-", "_")


def as_uuid(ref: Any) -> uuid.UUID | None:
    if isinstance(ref, uuid.UUID):
        return ref
    try:
        return uuid.UUID(str(ref).strip())
    except (ValueError, AttributeError):
        return None


def addon_snapshot(rule: PricingRule, price: Decimal | None = None) -> dict[str, str | None]:
    return {
        "id": str(rule.id),
        "slug": rule.slug,
        "name": rule.name,
        "price": str(money(rule.base_price if price is None else price)),
    }


@dataclass
class QuoteCalculation:
    shoot_type: str
    package: PricingRule
    addons: list[PricingRule]
    service_date: date
    line_items: list[QuoteLineItem]
    modifiers: list[QuoteLineItem]
    subtotal: Decimal
    total: Decimal
    group_size: int | None = None
    valid_until: datetime = field(default_factory=lambda: datetime.now(timezone.utc) + QUOTE_TTL)

    @property
    def addon_snapshots(self) -> list[dict[str, str | None]]:
        return [addon_snapshot(a) for a in self.addons]


class QuoteEngine:
    def __init__(self, session: Session) -> None:
        self._session = session

    # ── Rule resolution ──────────────────────────────────────────────────────

    def resolve_rule(self, ref: Any, rule_type: RuleType) -> PricingRule:
        label = rule_type.value
        uid = as_uuid(ref)
        rule: PricingRule | None
        if uid is not None:
            rule = self._session.get(PricingRule, uid)
        else:
            slug = str(ref).strip().lower()
            rule = self._session.exec(select(PricingRule).where(PricingRule.slug == slug)).first() if slug else None
        if rule is None:
            raise PricingValidationError(f"Unknown {label}: {ref}", status_code=404)
        if rule.rule_type != rule_type:
            raise PricingValidationError(f"{ref} is not a {label}")
        if not rule.active:
            raise PricingValidationError(f"The {label} '{rule.name}' is no longer available")
        return rule

    def resolve_selection(
        self, shoot_type: str, package_ref: Any, addon_refs: Iterable[Any]
    ) -> tuple[PricingRule, list[PricingRule]]:
        if not normalize_shoot_type(shoot_type):
            raise PricingValidationError("shoot_type is required")
        package = self.resolve_rule(package_ref, RuleType.package)
        pkg_shoot = (package.meta or {}).get("shoot_type") if isinstance(package.meta, dict) else None
        if pkg_shoot and normalize_shoot_type(pkg_shoot) != normalize_shoot_type(shoot_type):
            raise PricingValidationError(
                f"Package '{package.name}' does not belong to shoot type '{shoot_type}'"
            )
        addons: list[PricingRule] = []
        seen: set[uuid.UUID] = set()
        for ref in addon_refs:
            addon = self.resolve_rule(ref, RuleType.addon)
            if addon.id in seen:
                raise PricingValidationError(f"Duplicate add-on: {addon.name}")
            seen.add(addon.id)
            addons.append(addon)
        return package, addons

    # ── Pricing ──────────────────────────────────────────────────────────────

    @staticmethod
    def _is_weekend_modifier(mod: PricingRule) -> bool:
        meta = mod.meta if isinstance(mod.meta, dict) else {}
        return (
            mod.slug == "weekend-surcharge"
            or meta.get("applies_to") == "weekend"
            or mod.name.lower().startswith("weekend")
        )

    @staticmethod
    def _validated_group_size(package: PricingRule, group_size: int | None) -> int | None:
        """People to charge for: required for per-person packages, None otherwise."""
        meta = package.meta if isinstance(package.meta, dict) else {}
        if package.unit != "per_person" and not meta.get("price_per_person"):
            return None
        if group_size is None:
            raise PricingValidationError("Please say how many people are in the group")
        low, high = int(meta.get("min_people") or 2), int(meta.get("max_people") or MAX_GROUP_SIZE)
        if not low <= group_size <= high:
            raise PricingValidationError(f"'{package.name}' is for {low} to {high} people")
        return group_size

    def calculate_detailed(
        self,
        shoot_type: str,
        package_ref: Any,
        addon_refs: Iterable[Any],
        on_date: date,
        group_size: int | None = None,
    ) -> QuoteCalculation:
        package, addons = self.resolve_selection(shoot_type, package_ref, addon_refs)
        people = self._validated_group_size(package, group_size)

        line_items = [QuoteLineItem(
            label=f"{package.name}, {people} people" if people else package.name,
            amount=money(package.base_price * (people or 1)),
            unit=package.unit or "flat",
        )]
        for addon in addons:
            line_items.append(QuoteLineItem(label=addon.name, amount=money(addon.base_price), unit=addon.unit or "flat"))
        subtotal = money(sum((i.amount for i in line_items), Decimal("0")))

        modifiers: list[QuoteLineItem] = []
        if on_date.weekday() >= 5:  # Saturday=5, Sunday=6
            active_modifiers = self._session.exec(
                select(PricingRule)
                .where(PricingRule.rule_type == RuleType.modifier, PricingRule.active == True)  # noqa: E712
                .order_by(PricingRule.sort_order)
            ).all()
            for mod in active_modifiers:
                meta = mod.meta if isinstance(mod.meta, dict) else {}
                if not self._is_weekend_modifier(mod) or meta.get("type") != "percentage":
                    continue
                pct = Decimal(str(meta.get("value", 0))) / Decimal("100")
                modifiers.append(QuoteLineItem(label=mod.name, amount=money(subtotal * pct), unit="percentage"))

        total = money(subtotal + sum((m.amount for m in modifiers), Decimal("0")))
        return QuoteCalculation(
            shoot_type=shoot_type,
            package=package,
            addons=addons,
            service_date=on_date,
            line_items=line_items,
            modifiers=modifiers,
            subtotal=subtotal,
            total=total,
            group_size=people,
        )

    def calculate(self, req: QuoteRequest) -> QuoteResponse:
        calc = self.calculate_detailed(req.shoot_type, req.package_id, req.addon_ids, req.date, req.group_size)
        return QuoteResponse(
            id=uuid.uuid4(),  # Replaced by the persisted Quote id in the router
            package_id=calc.package.id,
            addon_ids=[a.id for a in calc.addons],
            line_items=calc.line_items,
            modifiers=calc.modifiers,
            subtotal=calc.subtotal,
            total=calc.total,
            valid_until=calc.valid_until,
        )
