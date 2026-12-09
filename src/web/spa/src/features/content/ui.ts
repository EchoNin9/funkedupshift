import { ApiError } from "./api";

/* Shared Content Studio styling + error helpers (keeps the pages visually consistent). */

export const inputCls =
  "rounded-md border border-border-hover bg-surface-3 px-3 py-2 text-sm text-text-primary placeholder-text-tertiary w-full";
export const labelCls = "block text-xs font-medium text-text-secondary mb-1";
export const primaryBtn =
  "rounded-md bg-accent-500 px-4 py-2 text-sm font-medium text-white hover:bg-accent-600 disabled:opacity-50";
export const secondaryBtn =
  "rounded-md border border-border-hover bg-surface-3 px-4 py-2 text-sm text-text-primary hover:bg-surface-3/80 disabled:opacity-50";
export const dangerBtn =
  "rounded-md border border-danger px-4 py-2 text-sm text-danger hover:bg-danger/10 disabled:opacity-50";
export const errorBox = "rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger";
export const noticeBox = "rounded-md border border-border-hover bg-surface-2 px-4 py-2 text-sm text-text-secondary";
export const chipCls = "rounded bg-surface-3 px-2 py-0.5 text-xs";

export function errorText(e: unknown): string {
  if (e instanceof ApiError && e.errors?.length) return e.errors.join(" ");
  return e instanceof Error ? e.message : String(e);
}

export const DEFAULT_TIMEZONE = "America/Vancouver";

const DATE_OPTS: Intl.DateTimeFormatOptions = {
  weekday: "short",
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
  timeZoneName: "short",
};

/** "Tue, Dec 8, 2026, 11:00 AM PST" in the draft's schedule timezone (falls back to Vancouver). */
export function formatInTimezone(iso: string | undefined, timeZone?: string): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(undefined, { ...DATE_OPTS, timeZone: timeZone || DEFAULT_TIMEZONE }).format(d);
  } catch {
    // Unknown IANA zone from the server: fall back rather than crash the page.
    return new Intl.DateTimeFormat(undefined, { ...DATE_OPTS, timeZone: DEFAULT_TIMEZONE }).format(d);
  }
}
