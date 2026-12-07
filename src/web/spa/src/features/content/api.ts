import { fetchWithAuth } from "../../utils/api";

/* Content Studio API client — see docs/content/README.md and
 * src/lambda/content/routes.py. Access tokens are WRITE-ONLY: the API never
 * returns one, so nothing here ever reads or caches a token value. */

export function getApiBaseUrl(): string | null {
  if (typeof window === "undefined") return null;
  const raw = (window as any).API_BASE_URL as string | undefined;
  return raw ? raw.replace(/\/$/, "") : null;
}

/* ── Types ─────────────────────────────────────────────────────────── */

export const DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"] as const;
export type Day = (typeof DAYS)[number];

export interface ContentSchedule {
  timezone: string;
  reels: { days: Day[]; windows: string[] };
  carousels: { perWeek: number };
  images: { perWeek: number };
  stories: { onPostDays: boolean };
}

export interface StyleProfile {
  notes: string;
  referencePostUrls: string[];
}

export interface IGAccount {
  accountId: string;
  ownerSub: string;
  handle: string;
  igUserId?: string;
  displayName?: string;
  styleProfile: StyleProfile;
  schedule: ContentSchedule;
  autoPublish: boolean;
  driveFolderId?: string;
  source: "manual" | "social-import";
  socialAccountRef?: string;
  /** null = the server couldn't tell (SSM error/throttling); shown as "Unknown". */
  hasToken: boolean | null;
  createdAt: string;
  updatedAt: string;
}

/** Editable fields. Empty strings clear optional fields on update. */
export interface AccountInput {
  handle: string;
  igUserId: string;
  displayName: string;
  styleProfile: StyleProfile;
  schedule: ContentSchedule;
  autoPublish: boolean;
  driveFolderId: string;
}

export const DEFAULT_SCHEDULE: ContentSchedule = {
  timezone: "America/Vancouver",
  reels: { days: ["TUE", "THU", "SAT", "SUN"], windows: ["11:00-12:00", "18:00-19:00"] },
  carousels: { perWeek: 2 },
  images: { perWeek: 2 },
  stories: { onPostDays: true },
};

export interface ImportResult {
  created: string[];
  updated: string[];
  skipped: { socialAccountRef: string; accountId?: string; reason: string }[];
}

export class ApiError extends Error {
  status: number;
  errors?: string[];
  body: Record<string, unknown>;
  constructor(message: string, status: number, body: Record<string, unknown>, errors?: string[]) {
    super(message);
    this.status = status;
    this.errors = errors;
    this.body = body;
  }
}

async function parseJsonOrThrow<T>(resp: Response): Promise<T> {
  const data = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
  if (!resp.ok) {
    const errors = Array.isArray(data.errors) ? (data.errors as string[]) : undefined;
    const message =
      (typeof data.error === "string" ? data.error : null) ??
      (errors && errors.length ? errors.join("; ") : null) ??
      `Request failed (${resp.status})`;
    throw new ApiError(message, resp.status, data, errors);
  }
  return data as T;
}

function requireBase(): string {
  const base = getApiBaseUrl();
  if (!base) throw new Error("API not configured");
  return base;
}

function jsonInit(method: string, body: unknown): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

/* ── Calls ─────────────────────────────────────────────────────────── */

export async function getMe(): Promise<{ canAccess: boolean; isAdmin: boolean }> {
  const resp = await fetchWithAuth(`${requireBase()}/content/me`);
  return parseJsonOrThrow(resp);
}

export async function listAccounts(opts: { all?: boolean } = {}): Promise<IGAccount[]> {
  const qs = opts.all ? "?all=true" : "";
  const resp = await fetchWithAuth(`${requireBase()}/content/accounts${qs}`);
  const data = await parseJsonOrThrow<{ accounts: IGAccount[] }>(resp);
  return data.accounts ?? [];
}

export async function createAccount(input: AccountInput): Promise<IGAccount> {
  const resp = await fetchWithAuth(`${requireBase()}/content/accounts`, jsonInit("POST", input));
  return (await parseJsonOrThrow<{ account: IGAccount }>(resp)).account;
}

function ownerQs(ownerSub?: string): string {
  return ownerSub ? `?ownerSub=${encodeURIComponent(ownerSub)}` : "";
}

export async function updateAccount(accountId: string, input: Partial<AccountInput>, ownerSub?: string): Promise<IGAccount> {
  const resp = await fetchWithAuth(
    `${requireBase()}/content/accounts/${encodeURIComponent(accountId)}${ownerQs(ownerSub)}`,
    jsonInit("PUT", input),
  );
  return (await parseJsonOrThrow<{ account: IGAccount }>(resp)).account;
}

/** Throws ApiError with status 409 (body.pendingCount) when the account has in-progress ideas/drafts and force is false. */
export async function deleteAccount(accountId: string, opts: { force?: boolean; ownerSub?: string } = {}): Promise<void> {
  const qs = new URLSearchParams();
  if (opts.force) qs.set("force", "true");
  if (opts.ownerSub) qs.set("ownerSub", opts.ownerSub);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const resp = await fetchWithAuth(`${requireBase()}/content/accounts/${encodeURIComponent(accountId)}${suffix}`, {
    method: "DELETE",
  });
  await parseJsonOrThrow(resp);
}

/** Write-only. The response is only {hasToken: true}. */
export async function setAccessToken(accountId: string, accessToken: string, ownerSub?: string): Promise<void> {
  const resp = await fetchWithAuth(
    `${requireBase()}/content/accounts/${encodeURIComponent(accountId)}/token${ownerQs(ownerSub)}`,
    jsonInit("PUT", { accessToken }),
  );
  await parseJsonOrThrow(resp);
}

export async function importSocialAccounts(): Promise<ImportResult> {
  const resp = await fetchWithAuth(`${requireBase()}/content/admin/import-social`, { method: "POST" });
  return parseJsonOrThrow(resp);
}
