"""The pricing catalog: seed, public listing, admin slug management, /quotes."""

import uuid
from decimal import Decimal

from sqlmodel import select

from app.models.pricing import PricingRule, RuleType
from app.models.quote import Quote
from app.seed import SEED_RULES, seed_pricing


def _active(session, rule_type):
    return session.exec(
        select(PricingRule).where(PricingRule.rule_type == rule_type, PricingRule.active == True)  # noqa: E712
    ).all()


def test_seed_creates_the_product_catalog(session, pricing):
    assert len(_active(session, RuleType.shoot_type)) == 6
    assert len(_active(session, RuleType.package)) == 17
    assert len(_active(session, RuleType.addon)) == 3
    assert len(_active(session, RuleType.modifier)) == 0  # weekend surcharge is off
    assert {r.slug for r in _active(session, RuleType.shoot_type)} == {
        "headshots", "group_headshots", "modeling", "group_modeling", "sports", "team_sports",
    }
    prices = {s: r.base_price for s, r in pricing.items()}
    assert prices["headshot-basic"] == 65 and prices["headshot-standard"] == 100
    assert prices["group-modeling-lg"] == 55 and prices["modeling-pro"] == 200
    assert (prices["extra-edits"], prices["rush"], prices["second-location"]) == (25, 50, 40)


def test_seed_metadata_is_enough_to_render_the_site(pricing):
    std = pricing["headshot-standard"]
    assert std.meta == {
        "shoot_type": "headshots", "photos": "5", "duration_hours": 0.75,
        "price_per_person": False, "popular": True,
    }
    group = pricing["group-headshot-md"]
    assert group.meta["price_per_person"] is True and group.unit == "per_person"
    assert group.meta["photos"] == "3 per person" and group.meta["duration_hours"] == 1.5
    assert group.description == "Priced per person — 3 photos each"
    assert pricing["rush"].meta == {"detail": "Receive photos in 48 hours"}
    assert pricing["headshots"].description.startswith("Professional headshots")
    assert pricing["weekend-surcharge"].meta["value"] == 15
    for slug, rule in pricing.items():
        if rule.rule_type == RuleType.package:
            assert {"shoot_type", "photos", "duration_hours", "price_per_person"} <= set(rule.meta), slug


def test_seed_is_idempotent(session, pricing):
    before = session.exec(select(PricingRule)).all()
    counts = seed_pricing(session)
    after = session.exec(select(PricingRule)).all()
    assert counts["created"] == 0 and counts["deactivated"] == 0
    assert len(before) == len(after) == len(SEED_RULES)
    assert {r.id for r in before} == {r.id for r in after}


def test_reseed_preserves_admin_price_but_refreshes_metadata(session, pricing):
    rule = pricing["headshot-standard"]
    rule.base_price = Decimal("120")
    rule.name = "Standard (edited)"
    rule.meta = {"stale": True}
    session.add(rule)
    session.commit()
    seed_pricing(session)
    session.refresh(rule)
    assert rule.base_price == Decimal("120")
    assert rule.name == "Standard"
    assert rule.meta["popular"] is True and "stale" not in rule.meta


def _legacy(session):
    legacy = [
        (RuleType.shoot_type, "Portraits"), (RuleType.shoot_type, "Headshots"),
        (RuleType.package, "30 Minutes"), (RuleType.package, "1 Hour"),
        (RuleType.addon, "Print Package"), (RuleType.addon, "Second Location"),
        (RuleType.modifier, "Weekend Surcharge"), (RuleType.modifier, "Holiday Surcharge"),
    ]
    rows = {}
    for rule_type, name in legacy:
        rows[name] = PricingRule(rule_type=rule_type, name=name, base_price=Decimal("40"))
        session.add(rows[name])
    custom = PricingRule(rule_type=RuleType.package, name="Brand Day (custom)", base_price=Decimal("999"))
    lookalike = PricingRule(rule_type=RuleType.addon, name="1 Hour", base_price=Decimal("1"))  # wrong type
    session.add_all([custom, lookalike])
    session.commit()
    return rows, custom, lookalike


def test_seed_deactivates_only_known_legacy_rules(session):
    rows, custom, lookalike = _legacy(session)
    counts = seed_pricing(session)
    for rule in [*rows.values(), custom, lookalike]:
        session.refresh(rule)
    for name in ("Portraits", "30 Minutes", "1 Hour", "Print Package", "Holiday Surcharge"):
        assert rows[name].active is False and rows[name].slug is None, name
    assert counts["deactivated"] == 5
    # Admin-created rules and wrong-type look-alikes are untouched
    assert custom.active is True and lookalike.active is True
    # Legacy rows reusing a new catalog name are adopted, not duplicated
    for name, slug in (("Headshots", "headshots"), ("Second Location", "second-location"),
                       ("Weekend Surcharge", "weekend-surcharge")):
        assert rows[name].slug == slug and rows[name].active is (slug != "weekend-surcharge")
        assert rows[name].base_price in (Decimal("40"), Decimal("0"))  # price/meta rules preserved or refreshed
    assert rows["Second Location"].base_price == Decimal("40")
    names = [r.name for r in session.exec(select(PricingRule).where(PricingRule.rule_type == RuleType.shoot_type)).all()]
    assert names.count("Headshots") == 1


def test_public_pricing_shows_a_single_catalog(client, session):
    _legacy(session)
    seed_pricing(session)
    rules = client.get("/api/v1/pricing").json()
    names = {r["name"] for r in rules}
    assert not names & {"30 Minutes", "Print Package", "Portraits", "Holiday Surcharge"}
    assert "1 Hour" not in {r["name"] for r in rules if r["rule_type"] == "package"}
    assert {r["slug"] for r in rules if r["rule_type"] == "package"} >= {"headshot-basic", "modeling-pro"}
    assert "Brand Day (custom)" in names  # admin-created rule still public


# ── admin slug management ────────────────────────────────────────────────────

def _create(client, **kw):
    body = {"rule_type": "addon", "name": "Drone", "base_price": "80", **kw}
    return client.post("/api/v1/admin/pricing-rules", json=body)


def test_admin_create_with_slug_and_duplicate_409(client, as_admin, pricing):
    resp = _create(client, slug="drone-coverage")
    assert resp.status_code == 201 and resp.json()["slug"] == "drone-coverage"
    assert _create(client, slug="drone-coverage", name="Other").status_code == 409
    assert _create(client, slug="rush", name="Other").status_code == 409  # seeded slug


def test_admin_create_rejects_bad_slugs_and_allows_none(client, as_admin):
    for bad in ["Has Space", "UPPER!", "-lead", "a/b", "x" * 64, ""]:
        assert _create(client, slug=bad).status_code == 422, bad
    assert _create(client).json()["slug"] is None
    assert _create(client, name="Another").status_code == 201  # several null slugs coexist


def test_admin_update_slug_validates_and_checks_uniqueness(client, as_admin, pricing):
    rush, edits = pricing["rush"], pricing["extra-edits"]
    resp = client.patch(f"/api/v1/admin/pricing-rules/{edits.id}", json={"slug": "rush"})
    assert resp.status_code == 409
    assert client.patch(f"/api/v1/admin/pricing-rules/{edits.id}", json={"slug": "BAD SLUG"}).status_code == 422
    # Re-saving a rule's own slug is fine
    assert client.patch(f"/api/v1/admin/pricing-rules/{rush.id}", json={"slug": "rush"}).status_code == 200
    assert client.patch(f"/api/v1/admin/pricing-rules/{edits.id}", json={"name": None}).status_code == 422
    resp = client.patch(f"/api/v1/admin/pricing-rules/{edits.id}", json={"slug": "more-edits"})
    assert resp.json()["slug"] == "more-edits"


# ── POST /quotes ─────────────────────────────────────────────────────────────

def _quote(client, **kw):
    body = {
        "session_id": "sess-1", "shoot_type": "headshots", "package_id": "headshot-standard",
        "addon_ids": [], "date": "2026-11-09", "location": "Riverside", **kw,
    }
    return client.post("/api/v1/quotes", json=body)


def test_quote_persists_addon_snapshots_and_ids(client, session, pricing, weekend_on):
    resp = _quote(client, addon_ids=[str(pricing["rush"].id), "extra-edits"], date="2026-11-14")
    assert resp.status_code == 200
    body = resp.json()
    assert body["package_id"] == str(pricing["headshot-standard"].id)
    assert body["addon_ids"] == [str(pricing["rush"].id), str(pricing["extra-edits"].id)]
    # 100 + 50 + 25 = 175, +15% weekend
    assert Decimal(body["subtotal"]) == Decimal("175.00")
    assert Decimal(body["modifiers"][0]["amount"]) == Decimal("26.25")
    assert Decimal(body["total"]) == Decimal("201.25")

    quote = session.get(Quote, uuid.UUID(body["id"]))
    assert quote.package_id == str(pricing["headshot-standard"].id)
    assert quote.service_date.isoformat() == "2026-11-14"
    assert quote.addons == [
        {"id": str(pricing["rush"].id), "slug": "rush", "name": "Rush Delivery", "price": "50.00"},
        {"id": str(pricing["extra-edits"].id), "slug": "extra-edits", "name": "Extra Edits", "price": "25.00"},
    ]
    assert quote.total == Decimal("201.25")


def test_quote_errors_are_4xx_never_500(client, session, pricing):
    assert _quote(client, package_id=str(uuid.uuid4())).status_code == 404
    assert _quote(client, package_id="nope").status_code == 404
    assert _quote(client, addon_ids=[str(uuid.uuid4())]).status_code == 404
    assert _quote(client, package_id="rush").status_code == 422  # not a package
    assert _quote(client, addon_ids=["headshot-basic"]).status_code == 422  # not an addon
    assert _quote(client, shoot_type="modeling").status_code == 422  # package/shoot mismatch
    assert _quote(client, addon_ids=["rush", "rush"]).status_code == 422
    pricing["extra-edits"].active = False
    session.add(pricing["extra-edits"])
    session.commit()
    assert _quote(client, addon_ids=["extra-edits"]).status_code == 422
    assert session.exec(select(Quote)).all() == []


def test_admin_pricing_rules_include_inactive(client, session, as_admin, pricing):
    pricing["rush"].active = False
    session.add(pricing["rush"])
    session.commit()
    resp = client.get("/api/v1/admin/pricing-rules")
    assert resp.status_code == 200
    rush = [r for r in resp.json() if r["slug"] == "rush"][0]
    assert rush["active"] is False
    public = client.get("/api/v1/pricing").json()
    assert all(r["slug"] != "rush" for r in public)
