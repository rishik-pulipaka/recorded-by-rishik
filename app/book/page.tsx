"use client";

import { Fragment, useState, useEffect, useCallback, useMemo, useRef } from "react";
import Link from "next/link";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Montserrat } from "next/font/google";
import { useRouter } from "next/navigation";
import {
  buildCatalog,
  formatMoney,
  isEmptyCatalog,
  toNumber,
  type Addon,
  type Catalog,
  type Package,
} from "@/lib/pricing";
import {
  getAvailability,
  getPricing,
  submitBooking,
  type AvailabilitySlot,
  type BookingPayload,
  type QuoteRequest,
} from "@/lib/api";
import {
  bookingEndIso,
  computeStartOptions,
  formatDuration,
  formatPacificRange,
  isValidDateString,
  isValidIso,
  pacificToday,
} from "@/lib/scheduling";
import { CONTACT_EMAIL } from "@/lib/contact";
import { useQuote, type QuoteState } from "./useQuote";

const mono = Montserrat({ subsets: ["latin"], weight: "400" });
const semibold = Montserrat({ subsets: ["latin"], weight: "600" });
const bold = Montserrat({ subsets: ["latin"], weight: "800" });

// ── Session storage key ────────────────────────────────────────────────────
const STORAGE_KEY = "rbr-booking-state";
const LOCATION_TBC = "To be confirmed";

// ── Form state shape ───────────────────────────────────────────────────────
interface SubmitAttempt {
  /** JSON of the exact payload that was sent */
  fingerprint: string;
  key: string;
}

interface BookingDraft {
  step: number;
  shootType: string;
  /** Package slug */
  packageId: string;
  /** Add-on slugs */
  addonIds: string[];
  /** People in the group; only used by per-person packages */
  groupSize: number | null;
  /** YYYY-MM-DD (Pacific business date) */
  date: string;
  /** Start of the chosen slot, ISO with offset, exactly as the availability API returned it */
  slotStart: string;
  locationType: "studio" | "client_choice" | "custom";
  locationAddress: string;
  name: string;
  email: string;
  phone: string;
  specialNotes: string;
  sessionId: string;
  /** Idempotency key of the last submit attempt; reused only for an identical payload */
  submitAttempt: SubmitAttempt | null;
}

const defaultDraft = (): BookingDraft => ({
  step: 1,
  shootType: "",
  packageId: "",
  addonIds: [],
  groupSize: null,
  date: "",
  slotStart: "",
  locationType: "client_choice",
  locationAddress: "",
  name: "",
  email: "",
  phone: "",
  specialNotes: "",
  sessionId: crypto.randomUUID(),
  submitAttempt: null,
});

const str = (v: unknown, fallback = "") => (typeof v === "string" ? v : fallback);

/**
 * Restore a draft from sessionStorage. Tolerates older drafts (timeSlot "9:00",
 * no quote/idempotency fields): unknown fields are dropped, and a draft with no
 * valid slot is sent back to the date & time step to re-pick against live availability.
 */
function restoreDraft(raw: unknown): BookingDraft {
  const base = defaultDraft();
  if (!raw || typeof raw !== "object") return base;
  const r = raw as Record<string, unknown>;
  const locationType =
    r.locationType === "studio" || r.locationType === "custom" || r.locationType === "client_choice"
      ? r.locationType
      : base.locationType;
  const attempt = r.submitAttempt as Partial<SubmitAttempt> | null | undefined;
  const draft: BookingDraft = {
    step: typeof r.step === "number" && r.step >= 1 && r.step <= 7 ? Math.floor(r.step) : 1,
    shootType: str(r.shootType),
    packageId: str(r.packageId),
    addonIds: Array.isArray(r.addonIds) ? r.addonIds.filter((a): a is string => typeof a === "string") : [],
    groupSize: typeof r.groupSize === "number" && Number.isInteger(r.groupSize) ? r.groupSize : null,
    date: str(r.date),
    slotStart: str(r.slotStart),
    locationType,
    locationAddress: str(r.locationAddress),
    name: str(r.name),
    email: str(r.email),
    phone: str(r.phone),
    specialNotes: str(r.specialNotes),
    sessionId: str(r.sessionId) || base.sessionId,
    submitAttempt:
      attempt && typeof attempt.fingerprint === "string" && typeof attempt.key === "string"
        ? { fingerprint: attempt.fingerprint, key: attempt.key }
        : null,
  };
  if (!isValidDateString(draft.date) || draft.date < pacificToday()) {
    draft.date = "";
    draft.slotStart = "";
  }
  if (!isValidIso(draft.slotStart)) draft.slotStart = "";
  if (!draft.date || !draft.slotStart) draft.step = Math.min(draft.step, 4);
  return draft;
}

function isGroupSizeOk(pkg: Package, size: number | null): boolean {
  return !pkg.pricePerPerson || (size !== null && size >= pkg.minPeople && size <= pkg.maxPeople);
}

/** Drop selections that no longer exist in the live catalog. */
function reconcileDraft(draft: BookingDraft, catalog: Catalog): { draft: BookingDraft; changed: boolean } {
  let next = draft;
  const patch = (p: Partial<BookingDraft>) => {
    next = { ...next, ...p };
  };
  if (next.shootType && !catalog.shootTypes.some((t) => t.id === next.shootType)) {
    patch({ shootType: "", packageId: "", addonIds: [], slotStart: "", step: Math.min(next.step, 1) });
  }
  if (next.packageId) {
    const pkg = catalog.packages.find((p) => p.id === next.packageId);
    if (!pkg || pkg.shootType !== next.shootType) {
      patch({ packageId: "", slotStart: "", step: Math.min(next.step, 2) });
    } else if (!isGroupSizeOk(pkg, next.groupSize) && next.step > 2) {
      // A saved draft from before group size was asked for.
      patch({ step: 2 });
    }
  }
  if (!next.shootType && next.step > 1) patch({ step: 1 });
  const validAddons = next.addonIds.filter((id) => catalog.addons.some((a) => a.id === id));
  if (validAddons.length !== next.addonIds.length) patch({ addonIds: validAddons });
  return { draft: next, changed: next !== draft };
}

// ── Per-step Zod schemas ───────────────────────────────────────────────────
const step6Schema = z.object({
  name: z.string().min(2, "Please enter your name"),
  email: z.string().email("Please enter a valid email"),
  phone: z.string().min(7, "Please enter your phone number"),
  specialNotes: z.string().optional(),
});

function locationLabel(draft: BookingDraft): string {
  if (draft.locationType === "studio") return "Studio";
  if (draft.locationType === "client_choice") return "Client's choice";
  return draft.locationAddress.trim();
}

const STEPS = ["Session Type", "Package", "Add-ons", "Date & Time", "Location", "Your Info", "Review"];

type CatalogState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; catalog: Catalog };

// ── Main component ─────────────────────────────────────────────────────────
export default function BookPage() {
  const router = useRouter();
  const [draft, setDraft] = useState<BookingDraft>(defaultDraft);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [hydrated, setHydrated] = useState(false);
  const [catalogState, setCatalogState] = useState<CatalogState>({ status: "loading" });
  const [catalogAttempt, setCatalogAttempt] = useState(0);
  const [notice, setNotice] = useState<string | null>(null);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const submittedRef = useRef(false);

  // Restore from sessionStorage
  useEffect(() => {
    try {
      const saved = sessionStorage.getItem(STORAGE_KEY);
      if (saved) setDraft(restoreDraft(JSON.parse(saved)));
    } catch {}
    setHydrated(true);
  }, []);

  // Persist on every change (never after a successful submit)
  useEffect(() => {
    if (hydrated && !submittedRef.current) sessionStorage.setItem(STORAGE_KEY, JSON.stringify(draft));
  }, [draft, hydrated]);

  // Load the pricing catalog from the API
  useEffect(() => {
    let cancelled = false;
    setCatalogState({ status: "loading" });
    getPricing()
      .then((rules) => {
        if (!cancelled) setCatalogState({ status: "ready", catalog: buildCatalog(rules) });
      })
      .catch((err) => {
        if (!cancelled) {
          setCatalogState({
            status: "error",
            message: err instanceof Error ? err.message : "Couldn't load pricing.",
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [catalogAttempt]);

  // Once the catalog is known, clear restored selections that no longer exist
  useEffect(() => {
    if (!hydrated || catalogState.status !== "ready") return;
    const { draft: cleaned, changed } = reconcileDraft(draftRef.current, catalogState.catalog);
    if (changed) {
      setDraft(cleaned);
      setNotice("Some selections from your earlier session are no longer offered and were cleared. Please choose again.");
    }
  }, [hydrated, catalogState]);

  const update = useCallback((patch: Partial<BookingDraft>) => {
    setDraft((prev) => ({ ...prev, ...patch }));
  }, []);

  const goTo = useCallback((step: number) => update({ step }), [update]);
  const next = useCallback(() => update({ step: Math.min(draft.step + 1, 7) }), [draft.step, update]);
  const back = useCallback(() => update({ step: Math.max(draft.step - 1, 1) }), [draft.step, update]);

  const catalog = catalogState.status === "ready" ? catalogState.catalog : null;
  const pkg = catalog?.packages.find((p) => p.id === draft.packageId) ?? null;
  const selectedAddons = catalog
    ? draft.addonIds.map((id) => catalog.addons.find((a) => a.id === id)).filter((a): a is Addon => !!a)
    : [];

  // Backend quote: needs a package and a date. Location is "To be confirmed" until it is chosen.
  const finalLocation = locationLabel(draft);
  const quoteParams: QuoteRequest | null =
    pkg && isGroupSizeOk(pkg, draft.groupSize) && draft.shootType && isValidDateString(draft.date) && draft.date >= pacificToday()
      ? {
          session_id: draft.sessionId,
          shoot_type: draft.shootType,
          package_id: pkg.id,
          addon_ids: selectedAddons.map((a) => a.id),
          date: draft.date,
          location: draft.step >= 6 && finalLocation ? finalLocation : LOCATION_TBC,
          group_size: pkg.pricePerPerson ? draft.groupSize : null,
        }
      : null;
  const { state: quoteState, retry: retryQuote, ensure: ensureQuote } = useQuote(quoteParams);

  const handleSubmit = async () => {
    if (!pkg || !quoteParams || !draft.slotStart) {
      setSubmitError("Your booking is incomplete. Please choose a package, date and time.");
      return;
    }
    setIsSubmitting(true);
    setSubmitError(null);
    try {
      // A fresh backend quote for exactly what is being submitted.
      const quote = await ensureQuote({ ...quoteParams, location: finalLocation || LOCATION_TBC });

      const payload: BookingPayload = {
        quote_id: quote.id,
        shoot_type: draft.shootType,
        package_id: pkg.id,
        addon_ids: quoteParams.addon_ids,
        start_time: draft.slotStart,
        end_time: bookingEndIso(draft.slotStart, pkg.durationHours),
        location: finalLocation || LOCATION_TBC,
        group_size: quoteParams.group_size,
        special_notes: draft.specialNotes || null,
        name: draft.name,
        email: draft.email,
        phone: draft.phone,
      };

      // Same payload => same Idempotency-Key (safe retry); changed payload => new key.
      const fingerprint = JSON.stringify(payload);
      const key =
        draft.submitAttempt?.fingerprint === fingerprint ? draft.submitAttempt.key : crypto.randomUUID();
      if (draft.submitAttempt?.key !== key) {
        setDraft((prev) => ({ ...prev, submitAttempt: { fingerprint, key } }));
      }

      const result = await submitBooking(payload, key);
      submittedRef.current = true;
      sessionStorage.removeItem(STORAGE_KEY);
      router.push(`/book/confirmation/${result.id}`);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Something went wrong. Please try again.";
      const status = (err as { status?: number }).status;
      setSubmitError(
        status === 409
          ? `${message}. Your details are saved. Review your selections or pick another time, then try again.`
          : `${message} Your details are still here. If it keeps failing, email ${CONTACT_EMAIL} and I'll book you in myself.`
      );
      // A quote the backend rejected (expired/used) must be replaced before the next attempt.
      if (/quote/i.test(message)) retryQuote();
    } finally {
      setIsSubmitting(false);
    }
  };

  if (!hydrated) {
    return (
      <div className="min-h-screen bg-primary flex items-center justify-center">
        <div className="w-6 h-6 border-2 border-white/20 border-t-white rounded-full animate-spin" />
      </div>
    );
  }

  if (catalogState.status === "loading") {
    return (
      <div className={`min-h-screen bg-primary text-secondary flex flex-col items-center justify-center gap-4 ${mono.className}`}>
        <div className="w-6 h-6 border-2 border-white/20 border-t-white rounded-full animate-spin" />
        <p className="text-sm text-white/50">Loading packages and pricing…</p>
      </div>
    );
  }

  if (catalogState.status === "error" || isEmptyCatalog(catalog)) {
    const isError = catalogState.status === "error";
    return (
      <div className={`min-h-screen bg-primary text-secondary flex items-center justify-center px-4 ${mono.className}`}>
        <div className="max-w-md text-center flex flex-col items-center gap-4">
          <h1 className={`text-2xl ${bold.className}`}>
            {isError ? "We couldn't load pricing" : "Booking isn't available right now"}
          </h1>
          <p className="text-sm text-white/60">
            {isError
              ? `${catalogState.message} Nothing has been submitted.`
              : "There are no packages available to book at the moment. Please check back soon or send me a message."}
          </p>
          <div className="flex gap-3">
            <button
              onClick={() => setCatalogAttempt((n) => n + 1)}
              className={`px-6 py-3 rounded-lg bg-white text-black text-sm hover:bg-stone-100 transition-colors ${semibold.className}`}
            >
              Try again
            </button>
            <Link
              href="/contact"
              className="px-6 py-3 rounded-lg border border-white/20 text-sm hover:bg-white/5 transition-colors"
            >
              Contact me
            </Link>
          </div>
        </div>
      </div>
    );
  }

  const readyCatalog = catalog as Catalog;

  return (
    <div className={`min-h-screen bg-primary text-secondary ${mono.className}`}>

      {/* ── Progress bar ──────────────────────────────────────────────── */}
      <div className="sticky top-0 z-10 bg-primary/95 backdrop-blur border-b border-white/10">
        <div className="max-w-5xl mx-auto px-4 py-4 flex items-center gap-2 overflow-x-auto scrollbar-hide">
          {STEPS.map((label, i) => {
            const n = i + 1;
            const done = n < draft.step;
            const active = n === draft.step;
            return (
              <div key={label} className="flex items-center gap-2 shrink-0">
                <button
                  onClick={() => done && goTo(n)}
                  disabled={!done}
                  className={`flex items-center gap-2 text-xs tracking-[1px] transition-colors ${
                    active ? semibold.className + " text-white" : done ? "text-white/60 cursor-pointer hover:text-white" : "text-white/25 cursor-default"
                  }`}
                >
                  <span
                    className={`w-6 h-6 rounded-full flex items-center justify-center text-xs shrink-0 transition-colors ${
                      active ? "bg-white text-black" : done ? "bg-white/20 text-white" : "bg-white/5 text-white/30"
                    }`}
                  >
                    {done ? "✓" : n}
                  </span>
                  <span className="hidden sm:block">{label}</span>
                </button>
                {i < STEPS.length - 1 && (
                  <span className="text-white/20 mx-1">›</span>
                )}
              </div>
            );
          })}
        </div>
        {/* Progress fill */}
        <div className="h-0.5 bg-white/5">
          <div
            className="h-full bg-white/60 transition-all duration-300"
            style={{ width: `${((draft.step - 1) / (STEPS.length - 1)) * 100}%` }}
          />
        </div>
      </div>

      {/* ── Layout ────────────────────────────────────────────────────── */}
      <div className="max-w-5xl mx-auto px-4 py-10 flex gap-8 items-start">

        {/* Form area */}
        <div className="flex-1 min-w-0">
          <div className="mb-8">
            <p className="text-xs tracking-[4px] text-white/40 mb-1">STEP {draft.step} OF 7</p>
            <h1 className={`text-2xl sm:text-3xl ${bold.className}`}>{STEPS[draft.step - 1]}</h1>
          </div>

          {notice && (
            <div className="mb-6 flex items-start justify-between gap-4 text-sm text-amber-300 border border-amber-400/20 bg-amber-400/5 rounded-lg p-3">
              <p>{notice}</p>
              <button onClick={() => setNotice(null)} className="text-xs text-white/40 hover:text-white shrink-0">
                dismiss
              </button>
            </div>
          )}

          {draft.step === 1 && (
            <Step1
              shootTypes={readyCatalog.shootTypes}
              value={draft.shootType}
              onChange={(v) => {
                update(
                  v === draft.shootType
                    ? { shootType: v }
                    : { shootType: v, packageId: "", slotStart: "" }
                );
                next();
              }}
            />
          )}
          {draft.step === 2 && (
            <Step2
              packages={readyCatalog.packages.filter((p) => p.shootType === draft.shootType)}
              value={draft.packageId}
              shootType={draft.shootType}
              onChange={(v) => {
                const picked = readyCatalog.packages.find((p) => p.id === v);
                const perPerson = !!picked?.pricePerPerson;
                update({
                  packageId: v,
                  ...(v === draft.packageId ? {} : { slotStart: "", groupSize: perPerson ? picked!.minPeople : null }),
                });
                // Per-person packages stay here to ask for the group size.
                if (!perPerson) next();
              }}
              groupSize={draft.groupSize}
              onGroupSize={(n) => update({ groupSize: n })}
              onNext={next}
              onBack={back}
            />
          )}
          {draft.step === 3 && (
            <Step3 addons={readyCatalog.addons} value={draft.addonIds} onChange={(v) => update({ addonIds: v })} onNext={next} onBack={back} />
          )}
          {draft.step === 4 && (
            <Step4
              date={draft.date}
              slotStart={draft.slotStart}
              durationHours={pkg?.durationHours ?? 1}
              onChange={(p) => update(p)}
              onNext={next}
              onBack={back}
            />
          )}
          {draft.step === 5 && (
            <Step5
              locationType={draft.locationType}
              address={draft.locationAddress}
              onChange={(p) => update(p)}
              onNext={next}
              onBack={back}
            />
          )}
          {draft.step === 6 && (
            <Step6
              name={draft.name}
              email={draft.email}
              phone={draft.phone}
              notes={draft.specialNotes}
              onChange={(p) => update(p)}
              onNext={next}
              onBack={back}
            />
          )}
          {draft.step === 7 && (
            <StepReview
              draft={draft}
              shootTypeName={readyCatalog.shootTypes.find((t) => t.id === draft.shootType)?.name}
              pkg={pkg}
              addons={selectedAddons}
              quoteState={quoteState}
              onRetryQuote={retryQuote}
              isSubmitting={isSubmitting}
              submitError={submitError}
              onSubmit={handleSubmit}
              onBack={back}
              onEdit={goTo}
            />
          )}
        </div>

        {/* Quote panel — desktop */}
        <div className="hidden lg:block w-72 shrink-0">
          <QuotePanel pkg={pkg} addons={selectedAddons} hasDate={!!quoteParams} quoteState={quoteState} onRetry={retryQuote} />
        </div>
      </div>

      {/* Quote panel — mobile (bottom) */}
      {pkg && draft.step < 7 && (
        <div className="lg:hidden sticky bottom-0 border-t border-white/10 bg-primary/95 backdrop-blur px-4 py-3">
          <QuotePanelMini hasDate={!!quoteParams} quoteState={quoteState} onRetry={retryQuote} />
        </div>
      )}
    </div>
  );
}

// ── Step 1: Shoot type ─────────────────────────────────────────────────────
function Step1({
  shootTypes,
  value,
  onChange,
}: {
  shootTypes: Catalog["shootTypes"];
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
      {shootTypes.map((t) => (
        <button
          key={t.id}
          onClick={() => onChange(t.id)}
          className={`text-left p-6 rounded-xl border transition-all duration-200 ${
            value === t.id ? "border-white bg-white/10" : "border-white/15 hover:border-white/40"
          }`}
        >
          <span className="text-2xl mb-3 block">{t.emoji}</span>
          <p className={`text-base ${semibold.className}`}>{t.name}</p>
          <p className="text-sm text-white/50 mt-1">{t.description}</p>
        </button>
      ))}
    </div>
  );
}

// ── Step 2: Package ────────────────────────────────────────────────────────
function Step2({
  packages,
  value,
  shootType,
  onChange,
  groupSize,
  onGroupSize,
  onNext,
  onBack,
}: {
  packages: Package[];
  value: string;
  shootType: string;
  onChange: (v: string) => void;
  groupSize: number | null;
  onGroupSize: (n: number | null) => void;
  onNext: () => void;
  onBack: () => void;
}) {
  const chosen = packages.find((p) => p.id === value);
  const askSize = !!chosen?.pricePerPerson;
  const sizeOk = !!chosen && isGroupSizeOk(chosen, groupSize);
  const isGroupType = shootType === "group_headshots" || shootType === "group_modeling" || packages.some((p) => p.pricePerPerson);
  return (
    <div className="flex flex-col gap-4">
      {isGroupType && (
        <p className="text-sm text-white/50 -mt-4 mb-2">Priced per person. Pick a group, then tell me how many people.</p>
      )}
      {packages.length === 0 && (
        <p className="text-sm text-white/50 border border-white/10 rounded-xl p-6">
          No packages are available for this session type right now. Go back and pick another, or{" "}
          <Link href="/contact" className="underline hover:text-white">send me a message</Link>.
        </p>
      )}
      {packages.map((pkg) => (
        <Fragment key={pkg.id}>
        <button
          onClick={() => onChange(pkg.id)}
          className={`text-left p-6 rounded-xl border transition-all duration-200 flex items-center justify-between gap-4 ${
            value === pkg.id ? "border-white bg-white/10" : "border-white/15 hover:border-white/40"
          }`}
        >
          <div className="flex-1">
            <div className="flex items-center gap-3">
              <p className={`text-base ${semibold.className}`}>{pkg.name}</p>
              {pkg.popular && (
                <span className="text-xs bg-white text-black px-2 py-0.5 rounded-full">Popular</span>
              )}
            </div>
            <p className="text-sm text-white/50 mt-0.5">{pkg.description}</p>
            {pkg.photos && <p className="text-xs text-white/30 mt-2">{pkg.photos} edited photos</p>}
          </div>
          <div className="text-right shrink-0">
            <p className={`text-2xl ${bold.className}`}>{formatMoney(pkg.price)}</p>
            {pkg.pricePerPerson && <p className="text-xs text-white/40">per person</p>}
          </div>
        </button>
        {askSize && pkg.id === chosen.id && (
          <div className="border border-white/15 rounded-xl p-6">
            <label htmlFor="group-size" className="block text-sm text-white/70 mb-2">
              How many people? ({chosen.minPeople} to {chosen.maxPeople})
            </label>
            <input
              id="group-size"
              type="number"
              inputMode="numeric"
              min={chosen.minPeople}
              max={chosen.maxPeople}
              step={1}
              value={groupSize ?? ""}
              onChange={(e) => {
                const n = Number(e.target.value);
                onGroupSize(e.target.value !== "" && Number.isInteger(n) ? n : null);
              }}
              className={`${inputCls(!sizeOk)} sm:w-40`}
            />
            {!sizeOk && (
              <p className="text-red-400 text-xs mt-2">
                This group is for {chosen.minPeople} to {chosen.maxPeople} people. Pick another group for a different size.
              </p>
            )}
          </div>
        )}
        </Fragment>
      ))}
      <NavRow onBack={onBack} onNext={askSize && sizeOk ? onNext : undefined} hideNext={!askSize} />
    </div>
  );
}

// ── Step 3: Add-ons ────────────────────────────────────────────────────────
function Step3({
  addons,
  value,
  onChange,
  onNext,
  onBack,
}: {
  addons: Addon[];
  value: string[];
  onChange: (v: string[]) => void;
  onNext: () => void;
  onBack: () => void;
}) {
  const toggle = (id: string) => {
    onChange(value.includes(id) ? value.filter((x) => x !== id) : [...value, id]);
  };

  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-white/50 -mt-4 mb-2">
        {addons.length ? "Optional — select any that apply" : "No add-ons are offered right now."}
      </p>
      {addons.map((addon) => {
        const selected = value.includes(addon.id);
        return (
          <button
            key={addon.id}
            onClick={() => toggle(addon.id)}
            className={`text-left p-5 rounded-xl border transition-all duration-200 flex items-center justify-between gap-4 ${
              selected ? "border-white bg-white/10" : "border-white/15 hover:border-white/40"
            }`}
          >
            <div className="flex items-center gap-4">
              <div
                className={`w-5 h-5 rounded border-2 flex items-center justify-center shrink-0 transition-colors ${
                  selected ? "bg-white border-white" : "border-white/30"
                }`}
              >
                {selected && <span className="text-black text-xs font-bold">✓</span>}
              </div>
              <div>
                <p className={`text-sm ${semibold.className}`}>{addon.name}</p>
                <p className="text-xs text-white/50 mt-0.5">{addon.detail}</p>
              </div>
            </div>
            <p className={`text-lg ${semibold.className} shrink-0`}>+{formatMoney(addon.price)}</p>
          </button>
        );
      })}
      <NavRow onBack={onBack} onNext={onNext} nextLabel="Continue" />
    </div>
  );
}

// ── Step 4: Date & Time (live availability) ────────────────────────────────
type AvailState =
  | { status: "idle" }
  | { status: "loading"; date: string }
  | { status: "error"; date: string; message: string }
  | { status: "ready"; date: string; slots: AvailabilitySlot[]; loadedAt: number };

function Step4({
  date,
  slotStart,
  durationHours,
  onChange,
  onNext,
  onBack,
}: {
  date: string;
  slotStart: string;
  durationHours: number;
  onChange: (p: Partial<BookingDraft>) => void;
  onNext: () => void;
  onBack: () => void;
}) {
  const [avail, setAvail] = useState<AvailState>({ status: "idle" });
  const [attempt, setAttempt] = useState(0);
  const dateOk = isValidDateString(date);
  const datePast = dateOk && date < pacificToday();

  useEffect(() => {
    if (!dateOk || datePast) {
      setAvail({ status: "idle" });
      return;
    }
    const ctrl = new AbortController();
    setAvail({ status: "loading", date });
    getAvailability(date, date, ctrl.signal)
      .then((slots) => setAvail({ status: "ready", date, slots, loadedAt: Date.now() }))
      .catch((err) => {
        if (ctrl.signal.aborted) return;
        setAvail({
          status: "error",
          date,
          message: err instanceof Error ? err.message : "Couldn't load availability.",
        });
      });
    return () => ctrl.abort();
  }, [date, dateOk, datePast, attempt]);

  const options = useMemo(
    () =>
      avail.status === "ready" && avail.date === date
        ? computeStartOptions(avail.slots, durationHours, avail.loadedAt)
        : [],
    [avail, date, durationHours]
  );
  const ready = avail.status === "ready" && avail.date === date;
  const selectedMs = slotStart ? new Date(slotStart).getTime() : NaN;
  const selectedValid = options.some((o) => o.selectable && new Date(o.slot.start).getTime() === selectedMs);

  // Clear a stored slot that is no longer valid for this date/package/availability.
  useEffect(() => {
    if (ready && slotStart && !selectedValid) onChange({ slotStart: "" });
  }, [ready, slotStart, selectedValid, onChange]);

  const hasOpenStart = options.some((o) => o.selectable);
  const anyFutureAvailable = options.some((o) => o.slot.available && o.reason !== "past");
  const canNext = ready && !!slotStart && selectedValid;

  return (
    <div className="flex flex-col gap-6">
      {/* Date */}
      <div>
        <label className="block text-sm text-white/70 mb-2">Select a date</label>
        <input
          type="date"
          value={date}
          min={pacificToday()}
          onChange={(e) => onChange({ date: e.target.value, slotStart: "" })}
          className="px-4 py-3 rounded-lg bg-white/5 border border-white/15 text-white focus:outline-none focus:border-white/40 w-full sm:w-auto [color-scheme:dark]"
        />
        {datePast && <p className="text-red-400 text-xs mt-2">Please choose today or a future date.</p>}
      </div>

      {/* Time slots */}
      {dateOk && !datePast && (
        <div>
          <label className="block text-sm text-white/70 mb-3">Select a start time</label>

          {avail.status === "loading" && (
            <div className="grid grid-cols-3 sm:grid-cols-4 gap-2" aria-busy="true" aria-label="Checking availability">
              {Array.from({ length: 8 }).map((_, i) => (
                <div key={i} className="h-10 rounded-lg bg-white/5 animate-pulse" />
              ))}
            </div>
          )}

          {avail.status === "error" && (
            <div className="border border-red-400/20 rounded-lg p-4 text-sm text-red-400 flex items-center justify-between gap-4">
              <p>{avail.message}</p>
              <button
                onClick={() => setAttempt((n) => n + 1)}
                className="px-4 py-2 rounded-lg border border-white/20 text-white text-xs hover:bg-white/5 shrink-0"
              >
                Retry
              </button>
            </div>
          )}

          {ready && avail.slots.length === 0 && (
            <p className="text-sm text-white/50 border border-white/10 rounded-lg p-4">
              I&apos;m not taking bookings on this day. Please pick another date.
            </p>
          )}

          {ready && avail.slots.length > 0 && !hasOpenStart && (
            <p className="text-sm text-white/50 border border-white/10 rounded-lg p-4">
              {anyFutureAvailable
                ? `There isn't an opening long enough for a ${formatDuration(durationHours)} session on this day. Try another date.`
                : "Every time on this day is booked or already past. Please pick another date."}
            </p>
          )}

          {ready && avail.slots.length > 0 && (
            <div className="grid grid-cols-3 sm:grid-cols-4 gap-2">
              {options.map((opt) => {
                const selected = new Date(opt.slot.start).getTime() === selectedMs && opt.selectable;
                return (
                  <button
                    key={opt.slot.start}
                    disabled={!opt.selectable}
                    onClick={() => onChange({ slotStart: opt.slot.start })}
                    title={
                      opt.reason === "booked"
                        ? "Already booked"
                        : opt.reason === "past"
                        ? "This time has passed"
                        : opt.reason === "too_short"
                        ? "Not enough open time for this package"
                        : undefined
                    }
                    className={`py-2.5 rounded-lg border text-sm transition-colors ${
                      selected
                        ? "border-white bg-white/15 font-semibold"
                        : opt.selectable
                        ? "border-white/15 hover:border-white/40"
                        : "border-white/5 text-white/20 line-through cursor-not-allowed"
                    }`}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          )}

          <p className="text-xs text-white/30 mt-3">
            All times are in Pacific Time. Duration is set by your chosen package ({formatDuration(durationHours)} session).
          </p>
        </div>
      )}

      <NavRow onBack={onBack} onNext={canNext ? onNext : undefined} nextLabel="Continue" />
    </div>
  );
}

// ── Step 5: Location ───────────────────────────────────────────────────────
function Step5({
  locationType,
  address,
  onChange,
  onNext,
  onBack,
}: {
  locationType: BookingDraft["locationType"];
  address: string;
  onChange: (p: Partial<BookingDraft>) => void;
  onNext: () => void;
  onBack: () => void;
}) {
  const options: { id: BookingDraft["locationType"]; label: string; detail: string }[] = [
    { id: "client_choice", label: "Client's choice", detail: "You pick the spot, I bring the gear" },
    { id: "custom", label: "Specific address", detail: "Enter a location and I'll confirm travel" },
  ];
  const canNext = locationType !== "custom" || address.trim().length > 3;

  return (
    <div className="flex flex-col gap-4">
      {options.map((opt) => (
        <button
          key={opt.id}
          onClick={() => onChange({ locationType: opt.id })}
          className={`text-left p-5 rounded-xl border transition-all duration-200 ${
            locationType === opt.id ? "border-white bg-white/10" : "border-white/15 hover:border-white/40"
          }`}
        >
          <p className={`text-sm ${semibold.className}`}>{opt.label}</p>
          <p className="text-xs text-white/50 mt-0.5">{opt.detail}</p>
        </button>
      ))}

      {locationType === "custom" && (
        <input
          type="text"
          value={address}
          onChange={(e) => onChange({ locationAddress: e.target.value })}
          placeholder="e.g. Santa Monica Pier, Santa Monica CA"
          className="px-4 py-3 rounded-lg bg-white/5 border border-white/15 text-white placeholder-white/25 focus:outline-none focus:border-white/40 w-full"
        />
      )}

      <NavRow onBack={onBack} onNext={canNext ? onNext : undefined} nextLabel="Continue" />
    </div>
  );
}

// ── Step 6: Contact info ───────────────────────────────────────────────────
function Step6({
  name,
  email,
  phone,
  notes,
  onChange,
  onNext,
  onBack,
}: {
  name: string;
  email: string;
  phone: string;
  notes: string;
  onChange: (p: Partial<BookingDraft>) => void;
  onNext: () => void;
  onBack: () => void;
}) {
  const {
    register,
    handleSubmit,
    formState: { errors },
  } = useForm<z.infer<typeof step6Schema>>({
    resolver: zodResolver(step6Schema),
    defaultValues: { name, email, phone, specialNotes: notes },
  });

  const onValid = (data: z.infer<typeof step6Schema>) => {
    onChange({ name: data.name, email: data.email, phone: data.phone, specialNotes: data.specialNotes ?? "" });
    onNext();
  };

  return (
    <form onSubmit={handleSubmit(onValid)} className="flex flex-col gap-5" noValidate>
      <div className="grid sm:grid-cols-2 gap-5">
        <FormField label="Full name" error={errors.name?.message}>
          <input {...register("name")} placeholder="Jane Smith" className={inputCls(!!errors.name)} />
        </FormField>
        <FormField label="Email" error={errors.email?.message}>
          <input {...register("email")} type="email" placeholder="jane@example.com" className={inputCls(!!errors.email)} />
        </FormField>
      </div>
      <FormField label="Phone number" error={errors.phone?.message}>
        <input {...register("phone")} type="tel" placeholder="(555) 123-4567" className={inputCls(!!errors.phone)} />
      </FormField>
      <FormField label="Special notes (optional)">
        <textarea
          {...register("specialNotes")}
          rows={3}
          placeholder="Any details about the shoot, wardrobe ideas, special requests..."
          className={`${inputCls(false)} resize-none`}
        />
      </FormField>
      <NavRow onBack={onBack} onNext={undefined} nextLabel="Review Booking" isSubmit />
    </form>
  );
}

// ── Step 7: Review ─────────────────────────────────────────────────────────
function StepReview({
  draft,
  shootTypeName,
  pkg,
  addons,
  quoteState,
  onRetryQuote,
  isSubmitting,
  submitError,
  onSubmit,
  onBack,
  onEdit,
}: {
  draft: BookingDraft;
  shootTypeName?: string;
  pkg: Package | null;
  addons: Addon[];
  quoteState: QuoteState;
  onRetryQuote: () => void;
  isSubmitting: boolean;
  submitError: string | null;
  onSubmit: () => void;
  onBack: () => void;
  onEdit: (step: number) => void;
}) {
  const when = pkg && draft.slotStart ? formatPacificRange(draft.slotStart, pkg.durationHours) : "";
  const quoteLoading = quoteState.status === "loading";

  return (
    <div className="flex flex-col gap-6">
      <p className="text-sm text-white/50">Review your booking before submitting.</p>

      {/* Summary cards */}
      {[
        { label: "Session Type", value: shootTypeName, step: 1 },
        {
          label: "Package",
          value: pkg ? `${pkg.name}, ${formatMoney(pkg.price)}${pkg.pricePerPerson ? ` per person, ${draft.groupSize} people` : ""}` : "",
          step: 2,
        },
        { label: "Add-ons", value: addons.length ? addons.map((a) => a.name).join(", ") : "None", step: 3 },
        { label: "Date & Time", value: when, step: 4 },
        {
          label: "Location",
          value:
            draft.locationType === "studio"
              ? "Studio / Indoor"
              : draft.locationType === "client_choice"
              ? "Client's choice"
              : draft.locationAddress,
          step: 5,
        },
        { label: "Contact", value: `${draft.name} · ${draft.email} · ${draft.phone}`, step: 6 },
      ].map(({ label, value, step }) => (
        <div key={label} className="flex items-start justify-between gap-4 p-4 rounded-xl border border-white/10">
          <div>
            <p className="text-xs text-white/40 tracking-[2px]">{label.toUpperCase()}</p>
            <p className={`text-sm mt-0.5 ${semibold.className}`}>{value || "—"}</p>
          </div>
          <button
            onClick={() => onEdit(step)}
            className="text-xs text-white/30 hover:text-white transition-colors shrink-0 mt-0.5"
          >
            edit
          </button>
        </div>
      ))}

      {/* Quote total — always from the backend */}
      <div className="border border-white/20 rounded-xl p-5 bg-white/5">
        <p className="text-xs text-white/40 tracking-[2px] mb-3">ESTIMATED TOTAL</p>
        <QuoteBreakdown quoteState={quoteState} onRetry={onRetryQuote} totalLabel="Total" />
        {quoteState.status === "ready" && (
          <p className="text-xs text-white/30 mt-2">
            * Final price confirmed by Rishik. Deposit details sent on confirmation.
          </p>
        )}
      </div>

      {draft.specialNotes && (
        <div className="text-sm text-white/50 border border-white/10 rounded-xl p-4">
          <p className="text-xs text-white/30 tracking-[2px] mb-1">YOUR NOTES</p>
          <p>{draft.specialNotes}</p>
        </div>
      )}

      {submitError && (
        <p role="alert" className="text-red-400 text-sm border border-red-400/20 rounded-lg p-3">{submitError}</p>
      )}

      <div className="flex gap-3 mt-2">
        <button onClick={onBack} className="px-5 py-3 border border-white/20 rounded-lg text-sm hover:bg-white/5 transition-colors">
          Back
        </button>
        <button
          onClick={onSubmit}
          disabled={isSubmitting || quoteLoading || !when}
          className={`flex-1 py-3 rounded-lg text-sm transition-colors ${semibold.className} tracking-[1px] ${
            isSubmitting || quoteLoading || !when ? "bg-white/20 text-white/40" : "bg-white text-black hover:bg-stone-100"
          }`}
        >
          {isSubmitting ? "Submitting..." : "Submit Booking Request"}
        </button>
      </div>
    </div>
  );
}

// ── Shared sub-components ──────────────────────────────────────────────────
function NavRow({
  onBack,
  onNext,
  nextLabel = "Continue",
  isSubmit = false,
  hideNext = false,
}: {
  onBack: () => void;
  onNext?: () => void;
  nextLabel?: string;
  isSubmit?: boolean;
  hideNext?: boolean;
}) {
  return (
    <div className="flex gap-3 mt-4">
      <button
        type="button"
        onClick={onBack}
        className="px-5 py-3 border border-white/20 rounded-lg text-sm hover:bg-white/5 transition-colors"
      >
        Back
      </button>
      {!hideNext && (
        <button
          type={isSubmit ? "submit" : "button"}
          onClick={isSubmit ? undefined : onNext}
          disabled={!isSubmit && !onNext}
          className={`flex-1 py-3 rounded-lg text-sm transition-colors ${semibold.className} tracking-[1px] ${
            isSubmit || onNext
              ? "bg-white text-black hover:bg-stone-100"
              : "bg-white/10 text-white/30 cursor-not-allowed"
          }`}
        >
          {nextLabel}
        </button>
      )}
    </div>
  );
}

function FormField({ label, error, children }: { label: string; error?: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <label className="text-sm text-white/70">{label}</label>
      {children}
      {error && <p className="text-red-400 text-xs">{error}</p>}
    </div>
  );
}

function inputCls(hasError: boolean) {
  return `w-full px-4 py-3 rounded-lg bg-white/5 border text-sm text-white placeholder-white/20 focus:outline-none focus:ring-1 focus:ring-white/30 transition-colors ${
    hasError ? "border-red-500/50" : "border-white/10 hover:border-white/20"
  }`;
}

// ── Quote panel ────────────────────────────────────────────────────────────
function signedMoney(amount: number | string) {
  const n = toNumber(amount);
  return `${n > 0 ? "+" : n < 0 ? "-" : ""}${formatMoney(Math.abs(n))}`;
}

/** Backend quote: line items, modifiers, subtotal and total. Handles loading / error / retry. */
function QuoteBreakdown({
  quoteState,
  onRetry,
  totalLabel,
}: {
  quoteState: QuoteState;
  onRetry: () => void;
  totalLabel: string;
}) {
  if (quoteState.status === "loading") {
    return (
      <div className="flex flex-col gap-2.5" aria-busy="true" aria-label="Calculating your quote">
        <div className="h-4 rounded bg-white/5 animate-pulse" />
        <div className="h-4 rounded bg-white/5 animate-pulse w-2/3" />
        <p className="text-xs text-white/40 mt-1">Calculating your quote…</p>
      </div>
    );
  }
  if (quoteState.status === "error") {
    return (
      <div className="text-sm">
        <p className="text-red-400">{quoteState.message}</p>
        <button
          onClick={onRetry}
          className="mt-3 px-4 py-2 rounded-lg border border-white/20 text-xs hover:bg-white/5 transition-colors"
        >
          Retry quote
        </button>
      </div>
    );
  }
  if (quoteState.status !== "ready") return null;

  const { quote } = quoteState;
  return (
    <>
      <div className="flex flex-col gap-2.5 text-sm">
        {quote.line_items.map((li, i) => (
          <div key={`${li.label}-${i}`} className="flex justify-between">
            <span className="text-white/60">{li.label}</span>
            <span>{formatMoney(li.amount)}</span>
          </div>
        ))}
        {quote.modifiers.map((m, i) => (
          <div key={`${m.label}-${i}`} className="flex justify-between text-amber-400">
            <span>{m.label}</span>
            <span>{signedMoney(m.amount)}</span>
          </div>
        ))}
        {quote.modifiers.length > 0 && (
          <div className="flex justify-between text-white/40 text-xs">
            <span>Subtotal</span>
            <span>{formatMoney(quote.subtotal)}</span>
          </div>
        )}
      </div>
      <div className={`flex justify-between mt-4 pt-4 border-t border-white/10 ${bold.className}`}>
        <span>{totalLabel}</span>
        <span>{formatMoney(quote.total)}</span>
      </div>
    </>
  );
}

function QuotePanel({
  pkg,
  addons,
  hasDate,
  quoteState,
  onRetry,
}: {
  pkg: Package | null;
  addons: Addon[];
  hasDate: boolean;
  quoteState: QuoteState;
  onRetry: () => void;
}) {
  return (
    <div className="border border-white/10 rounded-xl p-6 bg-white/3 sticky top-24">
      <p className={`text-xs tracking-[3px] text-white/40 mb-5 ${mono.className}`}>YOUR QUOTE</p>

      {!pkg ? (
        <p className="text-sm text-white/30">Select a package to see pricing</p>
      ) : !hasDate ? (
        <>
          <div className="flex flex-col gap-2.5 text-sm">
            <div className="flex justify-between">
              <span className="text-white/60">{pkg.name}{pkg.pricePerPerson ? " (per person)" : ""}</span>
              <span>{formatMoney(pkg.price)}</span>
            </div>
            {addons.map((a) => (
              <div key={a.id} className="flex justify-between">
                <span className="text-white/60">{a.name}</span>
                <span>+{formatMoney(a.price)}</span>
              </div>
            ))}
          </div>
          <p className="text-xs text-white/40 mt-4 pt-4 border-t border-white/10">
            Select a date for your final quote. Listed prices are catalog prices; weekend rates may apply.
          </p>
        </>
      ) : (
        <>
          <QuoteBreakdown quoteState={quoteState} onRetry={onRetry} totalLabel="Estimated Total" />
          {quoteState.status === "ready" && (
            <p className="text-xs text-white/30 mt-2">
              Confirmed by Rishik after submission.
            </p>
          )}
        </>
      )}
    </div>
  );
}

function QuotePanelMini({
  hasDate,
  quoteState,
  onRetry,
}: {
  hasDate: boolean;
  quoteState: QuoteState;
  onRetry: () => void;
}) {
  if (!hasDate) {
    return <p className="text-xs text-white/40 tracking-[1px]">Select a date for your final quote</p>;
  }
  if (quoteState.status === "ready") {
    return (
      <div className="flex items-center justify-between">
        <p className="text-xs text-white/40 tracking-[2px]">ESTIMATED TOTAL</p>
        <p className={`text-lg ${bold.className}`}>{formatMoney(quoteState.quote.total)}</p>
      </div>
    );
  }
  if (quoteState.status === "error") {
    return (
      <div className="flex items-center justify-between gap-3">
        <p className="text-xs text-red-400">Quote unavailable</p>
        <button onClick={onRetry} className="text-xs underline text-white/70">Retry</button>
      </div>
    );
  }
  return <p className="text-xs text-white/40 tracking-[2px]">Calculating your quote…</p>;
}
