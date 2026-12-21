// Scheduling helpers. Slots always come from GET /api/v1/availability;
// nothing here generates or assumes business hours. All display is Pacific Time.
import type { AvailabilitySlot } from "@/lib/api";

export const BUSINESS_TZ = "America/Los_Angeles";
const HOUR_MS = 3_600_000;

/** Today's calendar date (YYYY-MM-DD) in Pacific Time. */
export function pacificToday(now: Date = new Date()): string {
  return now.toLocaleDateString("en-CA", {
    timeZone: BUSINESS_TZ,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
}

export function isValidDateString(value: string): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(new Date(`${value}T12:00:00Z`).getTime());
}

export function isValidIso(value: string): boolean {
  return !!value && !Number.isNaN(new Date(value).getTime());
}

export function formatPacificTime(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-US", {
    timeZone: BUSINESS_TZ,
    hour: "numeric",
    minute: "2-digit",
  });
}

export function formatPacificDate(iso: string): string {
  return new Date(iso).toLocaleDateString("en-US", {
    timeZone: BUSINESS_TZ,
    weekday: "long",
    year: "numeric",
    month: "long",
    day: "numeric",
  });
}

/** "Tuesday, December 22, 2026" for a plain YYYY-MM-DD string. */
export function formatDateOnly(dateStr: string): string {
  if (!dateStr) return "";
  return new Date(`${dateStr}T12:00:00Z`).toLocaleDateString("en-US", {
    timeZone: "UTC",
    weekday: "long",
    year: "numeric",
    month: "long",
    day: "numeric",
  });
}

export function bookingEndMs(startIso: string, durationHours: number): number {
  return new Date(startIso).getTime() + Math.round(durationHours * HOUR_MS);
}

export function bookingEndIso(startIso: string, durationHours: number): string {
  return new Date(bookingEndMs(startIso, durationHours)).toISOString();
}

/** "Tuesday, December 22, 2026 · 9:00 AM – 9:45 AM PT" */
export function formatPacificRange(startIso: string, durationHours: number): string {
  const endIso = bookingEndIso(startIso, durationHours);
  return `${formatPacificDate(startIso)} · ${formatPacificTime(startIso)} – ${formatPacificTime(endIso)} PT`;
}

export function formatDuration(hours: number): string {
  const minutes = Math.round(hours * 60);
  if (minutes < 60) return `${minutes}-minute`;
  if (minutes % 60 === 0) return `${minutes / 60}-hour`;
  return `${(minutes / 60).toString().replace(/\.0+$/, "")}-hour`;
}

export type StartUnavailableReason = "booked" | "past" | "too_short";

export interface StartOption {
  slot: AvailabilitySlot;
  label: string;
  selectable: boolean;
  reason?: StartUnavailableReason;
}

/**
 * Turn the API's hourly slots into start-time options for a package duration.
 * A start is selectable only when it is in the future and every hourly slot
 * overlapped by [start, start + duration) exists, is available, and the slots
 * are contiguous through to the end of the session.
 */
export function computeStartOptions(
  slots: AvailabilitySlot[],
  durationHours: number,
  nowMs: number
): StartOption[] {
  const sorted = [...slots]
    .map((slot) => ({ slot, start: new Date(slot.start).getTime(), end: new Date(slot.end).getTime() }))
    .filter((s) => Number.isFinite(s.start) && Number.isFinite(s.end))
    .sort((a, b) => a.start - b.start);
  const durationMs = Math.round(durationHours * HOUR_MS);

  return sorted.map((entry) => {
    const { slot, start } = entry;
    const label = formatPacificTime(slot.start);
    const sessionEnd = start + durationMs;

    if (start <= nowMs) return { slot, label, selectable: false, reason: "past" as const };
    if (!slot.available) return { slot, label, selectable: false, reason: "booked" as const };

    let cursor = start;
    for (const other of sorted) {
      if (other.end <= start || other.start >= sessionEnd) continue; // not overlapped
      if (other.start > cursor) return { slot, label, selectable: false, reason: "too_short" as const }; // gap
      if (!other.slot.available) return { slot, label, selectable: false, reason: "booked" as const };
      cursor = Math.max(cursor, other.end);
    }
    if (cursor < sessionEnd) return { slot, label, selectable: false, reason: "too_short" as const };

    return { slot, label, selectable: true };
  });
}
