"""Seed the pricing catalog into the database (idempotent upsert by slug).

Run after the schema is in place (first deploy and whenever the catalog
changes):
  cd backend && python -m app.seed

The catalog mirrors the product the site sells: 6 shoot types, 17 packages
and 3 add-ons. The weekend surcharge exists but is switched off. Re-running is safe:
  * rules are matched by slug; missing ones are created
  * an existing rule's base_price is NEVER overwritten (admin edits win);
    name/description/unit/sort_order/active/meta are refreshed from the seed
  * the generic pre-catalog seed rules (no slug: "30 Minutes", "1 Hour",
    "Print Package", ...) are deactivated so the public pricing list shows a
    single catalog. Only exact known legacy name+type pairs are touched.
"""

from datetime import datetime, timezone
from decimal import Decimal
from sqlmodel import Session, select
from app.db import engine, create_db_and_tables
from app.models.pricing import PricingRule, RuleType


def _shoot(slug: str, name: str, description: str, emoji: str, sort: int) -> dict:
    return {
        "rule_type": RuleType.shoot_type, "slug": slug, "name": name, "description": description,
        "base_price": Decimal("0"), "unit": "flat", "sort_order": sort, "meta": {"emoji": emoji},
    }


def _package(
    slug: str, shoot_type: str, name: str, price: int, photos: str, description: str,
    duration_hours: float, sort: int, people: tuple[int, int] | None = None, popular: bool = False,
) -> dict:
    meta: dict = {
        "shoot_type": shoot_type,
        "photos": photos,
        "duration_hours": duration_hours,
        "price_per_person": people is not None,
    }
    if people:
        meta["min_people"], meta["max_people"] = people
    if popular:
        meta["popular"] = True
    return {
        "rule_type": RuleType.package, "slug": slug, "name": name, "description": description,
        "base_price": Decimal(price), "unit": "per_person" if people else "flat",
        "sort_order": sort, "meta": meta,
    }


def _addon(slug: str, name: str, detail: str, price: int, sort: int) -> dict:
    return {
        "rule_type": RuleType.addon, "slug": slug, "name": name, "description": detail,
        "base_price": Decimal(price), "unit": "flat", "sort_order": sort, "meta": {"detail": detail},
    }


SEED_RULES: list[dict] = [
    # ── Shoot types ───────────────────────────────────────────────────────────
    _shoot("headshots", "Headshots", "Professional headshots for LinkedIn, acting portfolios & directories", "💼", 1),
    _shoot("group_headshots", "Group Headshots", "Team & organization headshot sessions — priced per person", "👥", 2),
    _shoot("sports", "Sports: One Athlete", "Game coverage that follows one athlete", "🏀", 5),
    _shoot("team_sports", "Sports: Whole Team", "Game coverage for the full team, one flat price", "🏆", 6),
    _shoot("modeling", "Modeling", "Individual modeling & portfolio sessions", "✨", 3),
    _shoot("group_modeling", "Group Modeling", "Group modeling sessions — priced per person", "🌟", 4),

    # ── Packages ──────────────────────────────────────────────────────────────
    _package("headshot-basic", "headshots", "Basic", 65, "3", "Quick professional update", 0.5, 1),
    _package("headshot-standard", "headshots", "Standard", 100, "5", "Covers all the bases — the most popular choice", 0.75, 2, popular=True),
    _package("headshot-pro", "headshots", "Pro", 175, "10", "Full coverage with multiple looks", 1, 3),
    _package("group-headshot-sm", "group_headshots", "Small Group (2–4)", 55, "3 per person", "Priced per person — 3 photos each", 1, 4, people=(2, 4)),
    _package("group-headshot-md", "group_headshots", "Medium Group (5–9)", 45, "3 per person", "Priced per person — 3 photos each", 1.5, 5, people=(5, 9)),
    _package("group-headshot-lg", "group_headshots", "Large Group (10+)", 40, "3 per person", "Priced per person — 3 photos each", 2, 6, people=(10, 100)),
    _package("modeling-basic", "modeling", "Basic", 85, "6", "Essential portfolio starter", 1, 7),
    _package("modeling-standard", "modeling", "Standard", 130, "10–12", "Strong portfolio coverage", 1.5, 8),
    _package("modeling-pro", "modeling", "Pro", 200, "15–18", "Full portfolio build with multiple looks", 2, 9),
    _package("group-modeling-sm", "group_modeling", "Small Group (2–4)", 70, "6 per person", "Priced per person — 6 photos each", 1.5, 10, people=(2, 4)),
    _package("group-modeling-md", "group_modeling", "Medium Group (5–9)", 60, "6 per person", "Priced per person — 6 photos each", 2, 11, people=(5, 9)),
    _package("group-modeling-lg", "group_modeling", "Large Group (10+)", 55, "6 per person", "Priced per person — 6 photos each", 2.5, 12, people=(10, 100)),
    # Sports prices are per game, not per person. Durations fit the slot picker.
    _package("sports-basic", "sports", "Basic", 90, "10", "One athlete, up to one hour of a game", 1, 13),
    _package("sports-standard", "sports", "Full Game", 150, "20", "One athlete, warmups to final whistle, up to two hours", 2, 14, popular=True),
    _package("sports-pro", "sports", "Game Day", 225, "30", "One athlete, the full game plus posed portraits in uniform", 2.5, 15),
    _package("team-game", "team_sports", "Team Game", 300, "50", "One full game, up to two hours, photos of the whole team", 2, 16),
    _package("team-tournament", "team_sports", "Tournament", 500, "90", "Two or more games on the same day, up to four hours", 4, 17),

    # ── Add-ons ───────────────────────────────────────────────────────────────
    _addon("extra-edits", "Extra Edits", "+5 fully edited photos", 25, 1),
    _addon("rush", "Rush Delivery", "Receive photos in 48 hours", 50, 2),
    _addon("second-location", "Second Location", "Shoot at two different spots", 40, 3),

    # ── Modifiers ─────────────────────────────────────────────────────────────
    {
        "rule_type": RuleType.modifier, "slug": "weekend-surcharge", "name": "Weekend Surcharge",
        "description": "Applied to Saturday and Sunday bookings", "base_price": Decimal("0"),
        "unit": "percentage", "sort_order": 1,
        # Off: weekends cost the same as weekdays. Set active to turn it on.
        "active": False,
        "meta": {"type": "percentage", "value": 15, "applies_to": "weekend"},
    },
]

# Rules from the original generic seed (no slug). Matched on the exact
# (rule_type, name) pair; anything else an admin created is left alone.
LEGACY_RULES: set[tuple[RuleType, str]] = {
    (RuleType.shoot_type, "Portraits"),
    (RuleType.shoot_type, "Events"),
    (RuleType.shoot_type, "Products"),
    (RuleType.shoot_type, "Real Estate"),
    (RuleType.package, "30 Minutes"),
    (RuleType.package, "1 Hour"),
    (RuleType.package, "2 Hours"),
    (RuleType.package, "Half Day (4 hrs)"),
    (RuleType.package, "Full Day (8 hrs)"),
    (RuleType.addon, "Extra Edits (+5 photos)"),
    (RuleType.addon, "Rush Delivery (48h)"),
    (RuleType.addon, "Print Package"),
    (RuleType.modifier, "Holiday Surcharge"),
}
# Legacy rules whose (type, name) is reused by the new catalog: adopted
# (given a slug, keeping their admin-edited price) instead of duplicated.
ADOPTABLE_LEGACY: set[tuple[RuleType, str]] = {
    (RuleType.shoot_type, "Headshots"),
    (RuleType.addon, "Second Location"),
    (RuleType.modifier, "Weekend Surcharge"),
}

_REFRESHED_FIELDS = ("name", "description", "unit", "sort_order", "meta")


def seed_pricing(session: Session) -> dict[str, int]:
    """Upsert the catalog and retire legacy rules. Returns change counts."""
    counts = {"created": 0, "updated": 0, "deactivated": 0}
    all_rules = session.exec(select(PricingRule)).all()
    by_slug = {r.slug: r for r in all_rules if r.slug}
    unslugged = {(r.rule_type, r.name): r for r in all_rules if not r.slug}

    for data in SEED_RULES:
        rule = by_slug.get(data["slug"])
        if rule is None and (data["rule_type"], data["name"]) in ADOPTABLE_LEGACY:
            rule = unslugged.get((data["rule_type"], data["name"]))
            if rule is not None:
                rule.slug = data["slug"]
        if rule is None:
            session.add(PricingRule(**data))
            counts["created"] += 1
            continue
        for fld in _REFRESHED_FIELDS:
            setattr(rule, fld, data[fld])
        rule.rule_type = data["rule_type"]
        rule.active = data.get("active", True)
        rule.updated_at = datetime.now(timezone.utc)
        session.add(rule)
        counts["updated"] += 1

    for key, rule in unslugged.items():
        if key in LEGACY_RULES and rule.active:
            rule.active = False
            rule.updated_at = datetime.now(timezone.utc)
            session.add(rule)
            counts["deactivated"] += 1

    session.commit()
    return counts


def seed() -> None:
    create_db_and_tables()
    with Session(engine) as session:
        counts = seed_pricing(session)
        try:
            from app.routers.public import PRICING_CACHE_KEY
            from app.services import cache

            cache.delete(PRICING_CACHE_KEY)
        except Exception:
            pass
        print(
            f"Pricing seed: {counts['created']} created, {counts['updated']} refreshed, "
            f"{counts['deactivated']} legacy rules deactivated."
        )


if __name__ == "__main__":
    seed()
