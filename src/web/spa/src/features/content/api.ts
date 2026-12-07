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

/* ── Ideas, media, generation (see src/lambda/content/idea_routes.py) ── */

export type IdeaStatus =
  | "idea"
  | "generating"
  | "pending_approval"
  | "approved"
  | "rejected"
  | "scheduled"
  | "published"
  | "failed";

export type MediaSource = "owner" | "gemini" | "sonovid" | "drive";

export interface IdeaMedia {
  mediaId: string;
  kind: "image" | "video";
  contentType: string;
  size: number;
  source: MediaSource;
  isAiGenerated: boolean;
  description: string;
  filename: string;
  createdAt: string;
  /** Presigned GET, only on the /detail response; may be null. */
  url?: string | null;
}

export interface Idea {
  ideaId: string;
  accountId: string;
  title: string;
  notes: string;
  links: string[];
  status: IdeaStatus;
  origin: "owner" | "drive";
  media: IdeaMedia[];
  scriptPack?: Record<string, unknown> | null;
  awaitingSonovid?: boolean;
  generateAttempt: number;
  failureReason?: string | null;
  warnings?: string[];
  draftIds?: string[];
  createdAt: string;
  updatedAt: string;
}

export interface BrollAttribution {
  provider: string;
  photographer: string;
  photographerUrl: string;
  sourceUrl: string;
  videoId: string | number;
  query: string;
}

export interface Draft {
  draftId: string;
  ideaId: string;
  accountId: string;
  attempt: number;
  format: "REELS" | "CAROUSEL" | "IMAGE" | "STORIES";
  status: string;
  failureReason?: string | null;
  warnings: string[];
  mediaKeys: string[];
  mediaUrls: (string | null)[];
  caption: string;
  hashtags: string[];
  captionFull: string;
  is_ai_generated: boolean;
  brollAttribution: BrollAttribution[];
  width?: number;
  height?: number;
  durationSec?: number;
  createdAt: string;
}

export interface IdeaDetail {
  idea: Idea;
  account: { accountId: string; handle: string } | null;
  drafts: Draft[];
}

export interface IdeaInput {
  accountId: string;
  title: string;
  notes: string;
  links: string[];
}

/** Presigned S3 POST. Fields go first, the file LAST under fileField. */
export interface PresignedUpload {
  url: string;
  fields: Record<string, string>;
  method: "POST";
  fileField: string;
}

export const MEDIA_TYPES: Record<string, { kind: "image" | "video"; maxBytes: number }> = {
  "image/jpeg": { kind: "image", maxBytes: 25 * 1024 * 1024 },
  "image/png": { kind: "image", maxBytes: 25 * 1024 * 1024 },
  "image/webp": { kind: "image", maxBytes: 25 * 1024 * 1024 },
  "video/mp4": { kind: "video", maxBytes: 300 * 1024 * 1024 },
  "video/quicktime": { kind: "video", maxBytes: 300 * 1024 * 1024 },
};

export const MUSIC_TYPES: Record<string, { maxBytes: number }> = {
  "audio/mpeg": { maxBytes: 30 * 1024 * 1024 },
  "audio/mp4": { maxBytes: 30 * 1024 * 1024 },
  "audio/aac": { maxBytes: 30 * 1024 * 1024 },
  "audio/wav": { maxBytes: 30 * 1024 * 1024 },
  "audio/x-wav": { maxBytes: 30 * 1024 * 1024 },
};

export async function listIdeas(accountId?: string): Promise<Idea[]> {
  const qs = accountId ? `?accountId=${encodeURIComponent(accountId)}` : "";
  const resp = await fetchWithAuth(`${requireBase()}/content/ideas${qs}`);
  const data = await parseJsonOrThrow<{ ideas: Idea[] }>(resp);
  return data.ideas ?? [];
}

export async function createIdea(input: IdeaInput): Promise<Idea> {
  const resp = await fetchWithAuth(`${requireBase()}/content/ideas`, jsonInit("POST", input));
  return (await parseJsonOrThrow<{ idea: Idea }>(resp)).idea;
}

export async function getIdeaDetail(ideaId: string): Promise<IdeaDetail> {
  const resp = await fetchWithAuth(`${requireBase()}/content/ideas/${encodeURIComponent(ideaId)}/detail`);
  const data = await parseJsonOrThrow<IdeaDetail>(resp);
  return { idea: data.idea, account: data.account ?? null, drafts: data.drafts ?? [] };
}

export async function requestMediaUpload(
  ideaId: string,
  body: { contentType: string; size: number; filename: string; source: "owner" | "gemini"; isAiGenerated: boolean; description: string },
): Promise<{ mediaId: string; upload: PresignedUpload; maxBytes: number; expiresIn: number }> {
  const resp = await fetchWithAuth(
    `${requireBase()}/content/ideas/${encodeURIComponent(ideaId)}/media/upload-url`,
    jsonInit("POST", body),
  );
  return parseJsonOrThrow(resp);
}

export async function confirmMedia(
  ideaId: string,
  mediaId: string,
): Promise<{ media: IdeaMedia; idea: Idea; generationQueued: boolean }> {
  const resp = await fetchWithAuth(
    `${requireBase()}/content/ideas/${encodeURIComponent(ideaId)}/media/${encodeURIComponent(mediaId)}/confirm`,
    jsonInit("POST", {}),
  );
  return parseJsonOrThrow(resp);
}

/** Throws ApiError 409 when generation isn't allowed (no script pack, already generating, wrong status). */
export async function generateIdea(ideaId: string): Promise<{ idea: Idea; queued: boolean }> {
  const resp = await fetchWithAuth(`${requireBase()}/content/ideas/${encodeURIComponent(ideaId)}/generate`, {
    method: "POST",
  });
  return parseJsonOrThrow(resp);
}

/**
 * POST the file straight to S3 with the presigned form. Deliberately NOT
 * fetchWithAuth: S3 must not receive our Authorization header. Uses XHR only
 * for upload progress events. Resolves on 2xx (S3 answers 204).
 */
export function uploadToPresigned(
  upload: PresignedUpload,
  file: File,
  onProgress?: (fraction: number) => void,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    for (const [k, v] of Object.entries(upload.fields ?? {})) form.append(k, v);
    form.append(upload.fileField || "file", file);
    const xhr = new XMLHttpRequest();
    xhr.open(upload.method || "POST", upload.url);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress(e.loaded / e.total);
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve();
      else {
        const code = /<Code>([^<]+)<\/Code>/.exec(xhr.responseText || "")?.[1];
        reject(new Error(`Upload failed (${xhr.status}${code ? `: ${code}` : ""})`));
      }
    };
    xhr.onerror = () => reject(new Error("Upload failed (network error)"));
    xhr.onabort = () => reject(new Error("Upload aborted"));
    xhr.send(form);
  });
}

/* ── Machine API tokens, integrations, music beds ───────────────────── */

export interface MachineToken {
  tokenId: string;
  name: string;
  scopes: string[];
  createdAt: string;
  lastUsedAt: string | null;
  revoked: boolean;
  revokedAt: string | null;
  prefix: string;
}

export interface Integrations {
  pexels: { configured: boolean | null; param: string };
  googleDrive: { configured: boolean | null; param: string };
  lipsync: { enabled: boolean };
  llm: { provider: string };
}

export interface MusicTrack {
  trackId: string;
  size: number;
  lastModified: string;
}

export async function listTokens(): Promise<{ tokens: MachineToken[]; scopes: string[]; maxActive: number }> {
  const resp = await fetchWithAuth(`${requireBase()}/content/tokens`);
  const data = await parseJsonOrThrow<{ tokens: MachineToken[]; scopes: string[]; maxActive: number }>(resp);
  return { tokens: data.tokens ?? [], scopes: data.scopes ?? [], maxActive: data.maxActive ?? 5 };
}

/** The plaintext `token` is returned exactly once; callers must not persist it. 409 when the active limit is reached. */
export async function createToken(
  name: string,
  scopes: string[],
): Promise<{ token: string; record: MachineToken; note?: string }> {
  const resp = await fetchWithAuth(`${requireBase()}/content/tokens`, jsonInit("POST", { name, scopes }));
  return parseJsonOrThrow(resp);
}

export async function revokeToken(tokenId: string): Promise<void> {
  const resp = await fetchWithAuth(`${requireBase()}/content/tokens/${encodeURIComponent(tokenId)}`, {
    method: "DELETE",
  });
  await parseJsonOrThrow(resp);
}

export async function getIntegrations(): Promise<Integrations> {
  const resp = await fetchWithAuth(`${requireBase()}/content/integrations`);
  return parseJsonOrThrow(resp);
}

export async function listMusic(): Promise<{ tracks: MusicTrack[]; maxTracks: number }> {
  const resp = await fetchWithAuth(`${requireBase()}/content/music`);
  const data = await parseJsonOrThrow<{ tracks: MusicTrack[]; maxTracks: number }>(resp);
  return { tracks: data.tracks ?? [], maxTracks: data.maxTracks ?? 20 };
}

export async function requestMusicUpload(body: {
  contentType: string;
  size: number;
  filename: string;
}): Promise<{ trackId: string; upload: PresignedUpload; maxBytes: number; expiresIn: number }> {
  const resp = await fetchWithAuth(`${requireBase()}/content/music/upload-url`, jsonInit("POST", body));
  return parseJsonOrThrow(resp);
}

export async function deleteMusic(trackId: string): Promise<void> {
  const resp = await fetchWithAuth(`${requireBase()}/content/music/${encodeURIComponent(trackId)}`, {
    method: "DELETE",
  });
  await parseJsonOrThrow(resp);
}
