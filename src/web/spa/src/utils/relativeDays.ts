const DAY_MS = 24 * 60 * 60 * 1000;

/** Whole days elapsed since `iso` (floored, never negative), or null when missing/invalid. */
export function daysSince(iso?: string | null, now: Date = new Date()): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return null;
  return Math.max(0, Math.floor((now.getTime() - t) / DAY_MS));
}

/** "Checked today" / "Checked yesterday" / "Checked N days ago" / "Not checked yet". */
export function checkedAgo(iso?: string | null, now: Date = new Date()): string {
  const days = daysSince(iso, now);
  if (days === null) return "Not checked yet";
  if (days === 0) return "Checked today";
  if (days === 1) return "Checked yesterday";
  return `Checked ${days} days ago`;
}
