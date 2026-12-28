// Pricing catalog types + mapping helpers.
//
// The database (GET /api/v1/pricing) is the only source of pricing truth.
// Nothing in this file contains prices; it only maps API pricing rules into
// view models the booking flow and services page render. Quotes are always
// computed by the backend (POST /api/v1/quotes).

export type RuleType = "shoot_type" | "package" | "addon" | "modifier";

/** A pricing rule exactly as the API returns it. Decimals may arrive as strings. */
export interface PricingRule {
  id: string;
  rule_type: RuleType;
  slug: string | null;
  name: string;
  description: string | null;
  base_price: number | string;
  unit: string;
  active: boolean;
  sort_order: number;
  meta: Record<string, unknown> | null;
}

export interface ShootType {
  /** Slug, e.g. "headshots". Used as the shoot_type value sent to the API. */
  id: string;
  ruleId: string;
  name: string;
  description: string;
  emoji: string;
}

export interface Package {
  /** Slug, e.g. "headshot-basic". Sent to the API as package_id. */
  id: string;
  ruleId: string;
  shootType: string;
  name: string;
  description: string;
  /** Catalog price for display only; never used to compute a quote. */
  price: number;
  photos: string;
  durationHours: number;
  pricePerPerson: boolean;
  /** Group size limits; only meaningful when pricePerPerson is true. */
  minPeople: number;
  maxPeople: number;
  popular: boolean;
}

export interface Addon {
  /** Slug, e.g. "rush". Sent to the API as an addon_ids entry. */
  id: string;
  ruleId: string;
  name: string;
  detail: string;
  /** Catalog price for display only; never used to compute a quote. */
  price: number;
}

export interface Catalog {
  shootTypes: ShootType[];
  packages: Package[];
  addons: Addon[];
}

export const NEUTRAL_EMOJI = "📷";
const DEFAULT_DURATION_HOURS = 1;

/** Decimal-safe conversion: the API sends Decimals as strings or numbers. */
export function toNumber(value: number | string | null | undefined): number {
  if (value === null || value === undefined || value === "") return 0;
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : 0;
}

/** Format an amount for display: whole dollars when exact, otherwise cents. */
export function formatMoney(value: number | string | null | undefined): string {
  const n = toNumber(value);
  const isWhole = Math.abs(n - Math.round(n)) < 0.005;
  return `$${n.toLocaleString("en-US", {
    minimumFractionDigits: isWhole ? 0 : 2,
    maximumFractionDigits: 2,
  })}`;
}

export function isEmptyCatalog(catalog: Catalog | null | undefined): boolean {
  return !catalog || catalog.shootTypes.length === 0 || catalog.packages.length === 0;
}

function metaString(meta: PricingRule["meta"], key: string): string | undefined {
  const v = meta?.[key];
  if (typeof v === "string" && v.trim()) return v;
  if (typeof v === "number") return String(v);
  return undefined;
}

function bySortOrder(a: PricingRule, b: PricingRule): number {
  return a.sort_order - b.sort_order || a.name.localeCompare(b.name);
}

/** Map API pricing rules into catalog view models (active rules with a slug only). */
export function buildCatalog(rules: PricingRule[]): Catalog {
  const usable = rules.filter((r) => r.active && r.slug).sort(bySortOrder);

  const shootTypes: ShootType[] = usable
    .filter((r) => r.rule_type === "shoot_type")
    .map((r) => ({
      id: r.slug as string,
      ruleId: r.id,
      name: r.name,
      description: r.description ?? "",
      emoji: metaString(r.meta, "emoji") ?? NEUTRAL_EMOJI,
    }));

  const packages: Package[] = usable
    .filter((r) => r.rule_type === "package")
    .map((r) => {
      const hours = toNumber(r.meta?.duration_hours as number | string | undefined);
      return {
        id: r.slug as string,
        ruleId: r.id,
        shootType: metaString(r.meta, "shoot_type") ?? "",
        name: r.name,
        description: r.description ?? "",
        price: toNumber(r.base_price),
        photos: metaString(r.meta, "photos") ?? "",
        durationHours: hours > 0 ? hours : DEFAULT_DURATION_HOURS,
        pricePerPerson: r.meta?.price_per_person === true || r.unit === "per_person",
        minPeople: toNumber(r.meta?.min_people as number | string | undefined) || 2,
        maxPeople: toNumber(r.meta?.max_people as number | string | undefined) || 100,
        popular: r.meta?.popular === true,
      };
    })
    // A package must belong to a shoot type that is actually in the catalog.
    .filter((p) => shootTypes.some((t) => t.id === p.shootType));

  const addons: Addon[] = usable
    .filter((r) => r.rule_type === "addon")
    .map((r) => ({
      id: r.slug as string,
      ruleId: r.id,
      name: r.name,
      detail: metaString(r.meta, "detail") ?? r.description ?? "",
      price: toNumber(r.base_price),
    }));

  return { shootTypes, packages, addons };
}
