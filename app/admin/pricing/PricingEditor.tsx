"use client";

import { useState } from "react";
import { useAuth } from "@clerk/nextjs";
import { Montserrat } from "next/font/google";
import { updatePricingRuleBasePrice } from "@/lib/api";
import { toNumber, type PricingRule } from "@/lib/pricing";

const mono = Montserrat({ subsets: ["latin"], weight: "400" });
const semibold = Montserrat({ subsets: ["latin"], weight: "600" });

type Rule = PricingRule;

const TYPE_LABELS: Record<string, string> = {
  shoot_type: "Shoot Types",
  package: "Packages",
  addon: "Add-ons",
  modifier: "Modifiers",
};

function isPercentage(rule: Rule): boolean {
  return rule.unit === "percentage" || rule.meta?.type === "percentage";
}

/** The percentage comes from the rule's own meta.value, never a hardcoded number. */
function percentageLabel(rule: Rule): string {
  const value = rule.meta?.value;
  const n = typeof value === "number" || typeof value === "string" ? Number(value) : NaN;
  const appliesTo = typeof rule.meta?.applies_to === "string" ? ` · ${rule.meta.applies_to}` : "";
  return Number.isFinite(n) ? `${n}% (modifier${appliesTo})` : "Percentage modifier";
}

export default function PricingEditor({ initialRules }: { initialRules: Rule[] | null }) {
  const [rules, setRules] = useState<Rule[]>(initialRules ?? []);
  const [saving, setSaving] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const { getToken } = useAuth();

  if (!initialRules) {
    return (
      <div className={`border border-white/10 rounded-xl p-10 text-center text-white/30 text-sm ${mono.className}`}>
        Backend not connected — pricing rules will appear here once deployed.
        <br />
        <span className="text-xs mt-2 block">Default rules are seeded on first deploy via <code className="font-mono text-white/50">python -m app.seed</code></span>
      </div>
    );
  }

  const grouped = Object.entries(TYPE_LABELS).map(([type, label]) => ({
    type,
    label,
    rules: rules.filter((r) => r.rule_type === type),
  }));

  const handlePriceChange = async (id: string, newPrice: number) => {
    setSaving(id);
    setErrors((prev) => Object.fromEntries(Object.entries(prev).filter(([k]) => k !== id)));
    try {
      const updated = await updatePricingRuleBasePrice(await getToken(), id, newPrice);
      setRules((prev) => prev.map((r) => (r.id === id ? { ...r, base_price: updated.base_price } : r)));
    } catch (err) {
      setErrors((prev) => ({
        ...prev,
        [id]: err instanceof Error ? err.message : "Couldn't save the price.",
      }));
    }
    setSaving(null);
  };

  return (
    <div className={`flex flex-col gap-8 ${mono.className}`}>
      {grouped.map(({ type, label, rules: group }) => (
        <div key={type}>
          <p className="text-xs tracking-[4px] text-white/40 mb-4">{label.toUpperCase()}</p>
          <div className="flex flex-col gap-2">
            {group.map((rule) => (
              <div
                key={rule.id}
                className={`border rounded-xl p-4 flex flex-wrap items-center justify-between gap-4 transition-colors ${
                  rule.active ? "border-white/10" : "border-white/5 opacity-50"
                }`}
              >
                <div className="flex-1">
                  <p className={`text-sm ${semibold.className}`}>{rule.name}</p>
                  {rule.slug && <p className="text-[10px] tracking-[1px] text-white/25 mt-0.5">{rule.slug}</p>}
                  {rule.description && <p className="text-xs text-white/40 mt-0.5">{rule.description}</p>}
                </div>
                {!isPercentage(rule) && (
                  <div className="flex items-center gap-2">
                    <span className="text-white/40 text-sm">$</span>
                    <input
                      key={String(rule.base_price)}
                      type="number"
                      defaultValue={toNumber(rule.base_price)}
                      min={0}
                      step={5}
                      onBlur={(e) => {
                        const val = parseFloat(e.target.value);
                        if (!isNaN(val) && val !== toNumber(rule.base_price)) handlePriceChange(rule.id, val);
                      }}
                      className="w-20 px-2 py-1.5 rounded-lg bg-white/5 border border-white/10 text-sm text-white focus:outline-none focus:border-white/30 text-right"
                    />
                    {saving === rule.id && <span className="text-xs text-white/30">saving…</span>}
                  </div>
                )}
                {isPercentage(rule) && (
                  <p className="text-sm text-white/50">{percentageLabel(rule)}</p>
                )}
                {errors[rule.id] && (
                  <p role="alert" className="text-xs text-red-400 basis-full">{errors[rule.id]}</p>
                )}
              </div>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
