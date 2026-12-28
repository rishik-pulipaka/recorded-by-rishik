"""Unit tests for the quote engine: the money math clients are charged by."""

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.pricing import PricingRule, RuleType
from app.schemas.quote import QuoteRequest
from app.services.quote_engine import PricingValidationError, QuoteEngine

MONDAY = date(2026, 11, 9)
SATURDAY = date(2026, 11, 14)
SUNDAY = date(2026, 11, 15)


def _req(package_id, addon_ids=(), on=MONDAY, shoot_type="headshots", **kw):
    return QuoteRequest(
        session_id="sess-1",
        shoot_type=shoot_type,
        package_id=package_id,
        addon_ids=list(addon_ids),
        date=on,
        location="Riverside",
        **kw,
    )


def test_package_only_weekday_total(session, pricing):
    result = QuoteEngine(session).calculate(_req(pricing["headshot-standard"].id))
    assert result.subtotal == Decimal("100.00")
    assert result.modifiers == []
    assert result.total == Decimal("100.00")
    assert result.package_id == pricing["headshot-standard"].id
    assert result.addon_ids == []


def test_package_can_be_referenced_by_slug(session, pricing):
    result = QuoteEngine(session).calculate(_req("headshot-pro"))
    assert result.total == Decimal("175.00")
    assert result.package_id == pricing["headshot-pro"].id


def test_addons_are_added(session, pricing):
    result = QuoteEngine(session).calculate(
        _req(pricing["headshot-standard"].id, [pricing["rush"].id, "extra-edits"])
    )
    assert result.subtotal == Decimal("175.00")
    assert result.total == Decimal("175.00")
    assert [i.label for i in result.line_items] == ["Standard", "Rush Delivery", "Extra Edits"]
    assert result.addon_ids == [pricing["rush"].id, pricing["extra-edits"].id]


def test_inactive_addon_is_rejected(session, pricing):
    pricing["rush"].active = False
    session.add(pricing["rush"])
    session.commit()
    with pytest.raises(PricingValidationError) as exc:
        QuoteEngine(session).calculate(_req(pricing["headshot-standard"].id, [pricing["rush"].id]))
    assert exc.value.status_code == 422


@pytest.mark.parametrize("day", [SATURDAY, SUNDAY])
def test_weekend_modifier_applies_on_weekend(session, pricing, day, weekend_on):
    result = QuoteEngine(session).calculate(_req(pricing["headshot-standard"].id, on=day))
    # 15% weekend surcharge on the $100 package
    assert len(result.modifiers) == 1
    assert result.modifiers[0].amount == Decimal("15.00")
    assert result.total == Decimal("115.00")


def test_weekend_modifier_applies_to_package_plus_addons(session, pricing, weekend_on):
    result = QuoteEngine(session).calculate(
        _req(pricing["modeling-pro"].id, [pricing["second-location"].id], on=SATURDAY, shoot_type="modeling")
    )
    assert result.subtotal == Decimal("240.00")
    assert result.modifiers[0].amount == Decimal("36.00")
    assert result.total == Decimal("276.00")


def test_weekend_modifier_not_applied_on_weekday(session, pricing):
    result = QuoteEngine(session).calculate(_req(pricing["headshot-standard"].id, on=MONDAY))
    assert result.modifiers == []


def test_money_is_quantized_to_cents(session, pricing, weekend_on):
    pricing["headshot-basic"].base_price = Decimal("65.333")
    session.add(pricing["headshot-basic"])
    session.commit()
    result = QuoteEngine(session).calculate(_req(pricing["headshot-basic"].id, on=SATURDAY))
    assert result.subtotal == Decimal("65.33")
    assert result.modifiers[0].amount == Decimal("9.80")
    assert result.total == Decimal("75.13")


def test_unknown_package_is_typed_404(session, pricing):
    with pytest.raises(PricingValidationError) as exc:
        QuoteEngine(session).calculate(_req(uuid.uuid4()))
    assert exc.value.status_code == 404
    with pytest.raises(PricingValidationError):
        QuoteEngine(session).calculate(_req("no-such-slug"))


def test_package_must_be_a_package_rule(session, pricing):
    with pytest.raises(PricingValidationError) as exc:
        QuoteEngine(session).calculate(_req(pricing["rush"].id))
    assert exc.value.status_code == 422
    with pytest.raises(PricingValidationError):
        QuoteEngine(session).calculate(_req(pricing["headshot-basic"].id, [pricing["modeling-basic"].id]))


def test_inactive_package_is_rejected(session, pricing):
    pricing["headshot-basic"].active = False
    session.add(pricing["headshot-basic"])
    session.commit()
    with pytest.raises(PricingValidationError):
        QuoteEngine(session).calculate(_req(pricing["headshot-basic"].id))


def test_shoot_type_must_match_package(session, pricing):
    with pytest.raises(PricingValidationError) as exc:
        QuoteEngine(session).calculate(_req(pricing["headshot-basic"].id, shoot_type="modeling"))
    assert exc.value.status_code == 422
    # Display-name spellings of the shoot type are accepted
    ok = QuoteEngine(session).calculate(
        _req(pricing["group-headshot-sm"].id, shoot_type="Group Headshots", group_size=3)
    )
    assert ok.total == Decimal("165.00")  # 3 people at $55


def test_package_without_shoot_type_meta_accepts_any_shoot_type(session):
    rule = PricingRule(rule_type=RuleType.package, name="Custom", base_price=Decimal("10"), meta=None)
    session.add(rule)
    session.commit()
    result = QuoteEngine(session).calculate(_req(rule.id, shoot_type="anything"))
    assert result.total == Decimal("10.00")


def test_duplicate_addons_rejected_even_across_uuid_and_slug(session, pricing):
    with pytest.raises(PricingValidationError) as exc:
        QuoteEngine(session).calculate(
            _req(pricing["headshot-basic"].id, [pricing["rush"].id, "rush"])
        )
    assert exc.value.status_code == 422
