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

export type DraftStatus =
  | "idea"
  | "generating"
  | "pending_approval"
  | "approved"
  | "rejected"
  | "scheduled"
  | "published"
  | "failed";
export type DraftFormat = "REELS" | "CAROUSEL" | "IMAGE" | "STORIES";

/** url is a presigned S3 GET (~1h expiry); reload the list to refresh it. */
export interface DraftMedia {
  key: string;
  url: string;
  mimeType: string;
}

export interface Draft {
  draftId: string;
  ownerSub: string;
  accountId: string;
  ideaId?: string;
  status: DraftStatus;
  format?: DraftFormat;
  mediaKeys?: string[];
  /** Attached by the server, same order as mediaKeys. */
  media?: DraftMedia[];
  caption?: string;
  /** Without the leading '#'. */
  hashtags?: string[];
  isAiGenerated?: boolean;
  storyText?: string;
  /** UTC ISO. */
  scheduledAt?: string;
  /** ISO with offset in the account timezone. */
  scheduledAtLocal?: string;
  scheduleTimezone?: string;
  socialPostId?: string;
  approvedAt?: string;
  rejectedAt?: string;
  rejectNote?: string;
  publishedAt?: string;
  permalink?: string;
  igMediaId?: string;
  error?: string;
  createdAt: string;
  updatedAt?: string;
}

/** Server-enforced limits, mirrored for live counters only. */
export const CAPTION_MAX_CHARS = 2200;
export const HASHTAGS_MAX = 30;
export const REJECT_NOTE_MAX = 1000;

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

/* ── Drafts (approval queue) ──────────────────────────────────────── */

/** Newest first. */
export async function listDrafts(opts: { status?: DraftStatus[]; accountId?: string } = {}): Promise<Draft[]> {
  const qs = new URLSearchParams();
  if (opts.status?.length) qs.set("status", opts.status.join(","));
  if (opts.accountId) qs.set("accountId", opts.accountId);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const resp = await fetchWithAuth(`${requireBase()}/content/drafts${suffix}`);
  const data = await parseJsonOrThrow<{ drafts: Draft[] }>(resp);
  return data.drafts ?? [];
}

function draftUrl(draftId: string, action?: string): string {
  return `${requireBase()}/content/drafts/${encodeURIComponent(draftId)}${action ? `/${action}` : ""}`;
}

/** Only while pending_approval (409 otherwise); 400 {errors} on caption/hashtag limits. */
export async function updateDraft(draftId: string, input: { caption?: string; hashtags?: string[] }): Promise<Draft> {
  const resp = await fetchWithAuth(draftUrl(draftId), jsonInit("PATCH", input));
  return (await parseJsonOrThrow<{ draft: Draft }>(resp)).draft;
}

/** Returns the draft as "scheduled". 409 = wrong status / no token / no free slot; 502 = publisher hand-off failed. */
export async function approveDraft(draftId: string): Promise<Draft> {
  const resp = await fetchWithAuth(draftUrl(draftId, "approve"), { method: "POST" });
  return (await parseJsonOrThrow<{ draft: Draft }>(resp)).draft;
}

/** Allowed from pending_approval or scheduled (cancels the scheduled post). */
export async function rejectDraft(draftId: string, note?: string): Promise<Draft> {
  const resp = await fetchWithAuth(draftUrl(draftId, "reject"), jsonInit("POST", { note: note ?? "" }));
  return (await parseJsonOrThrow<{ draft: Draft }>(resp)).draft;
}

/** Rejects the draft and re-queues its idea. 409 if scheduled (reject first) or it has no idea. */
export async function regenerateDraft(draftId: string): Promise<{ draft: Draft; idea: unknown }> {
  const resp = await fetchWithAuth(draftUrl(draftId, "regenerate"), { method: "POST" });
  return parseJsonOrThrow(resp);
}
