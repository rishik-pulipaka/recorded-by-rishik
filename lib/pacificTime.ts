// Shoot times are always Pacific Time, wherever the client's browser is.
export const BUSINESS_TZ = "America/Los_Angeles";

/** Minutes that Pacific Time is ahead of UTC at a given instant (negative). */
function pacificOffsetMinutes(at: Date): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: BUSINESS_TZ,
    hourCycle: "h23",
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
  }).formatToParts(at);
  const n = (type: string) => Number(parts.find((p) => p.type === type)?.value);
  const wall = Date.UTC(n("year"), n("month") - 1, n("day"), n("hour"), n("minute"));
  return Math.round((wall - at.getTime()) / 60000);
}

/**
 * Turns a calendar date ("2027-01-15") and a Pacific clock time ("9:00" or
 * "09:00") into the exact instant. Throws if either one is malformed.
 */
export function pacificToDate(date: string, time: string): Date {
  const d = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date);
  const t = /^(\d{1,2}):(\d{2})$/.exec(time);
  if (!d || !t) throw new Error("Please choose a date and time.");
  const wall = Date.UTC(+d[1], +d[2] - 1, +d[3], +t[1], +t[2]);
  const guess = new Date(wall - pacificOffsetMinutes(new Date(wall)) * 60000);
  // Second pass settles the days when the clocks change.
  return new Date(wall - pacificOffsetMinutes(guess) * 60000);
}
