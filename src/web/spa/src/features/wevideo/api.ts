import { fetchWithAuth } from "../../utils/api";

/* Client for the /wevideo/* API (src/lambda/wevideo/routes.py). */

export type MediaKind = "video" | "image" | "audio";
export type RenderStatus = "PROCESSING" | "COMPLETED" | "FAILED" | "NOT_FOUND";

export interface WeVideoStatus {
  configured: boolean;
  authMode: "simple" | "hmac" | null;
}

export interface MediaItem {
  mediaId: string;
  filename: string;
  contentType: string;
  kind: MediaKind;
  size: number;
  status: "pending" | "ready";
  createdAt: string;
  previewUrl?: string;
}

export interface Clip {
  mediaId: string;
  durationMs: number;
  kind?: MediaKind;
}

export interface Render {
  jobId: string;
  projectId: string;
  status: RenderStatus;
  createdAt: string;
  updatedAt?: string;
  completedAt?: string;
  resolution?: string;
  error?: string;
  downloadUrl?: string;
  thumbnailUrl?: string;
  youtubeUrl?: string;
}

export interface Project {
  projectId: string;
  title: string;
  clips: Clip[];
  resolution: string;
  timelineXml?: string;
  createdAt: string;
  updatedAt: string;
  renders?: Render[];
}

export const RESOLUTIONS = ["240p", "360p", "480p", "720p", "1080p", "2160p"];

function base(): string {
  const raw = (window as any).API_BASE_URL as string | undefined;
  if (!raw) throw new Error("API is not configured");
  return raw.replace(/\/$/, "");
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetchWithAuth(`${base()}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers as Record<string, string>) },
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error((data as any)?.error || `Request failed (${resp.status})`);
  return data as T;
}

const json = (body: unknown) => JSON.stringify(body);

export const wevideoApi = {
  status: () => call<WeVideoStatus>("/wevideo/status"),

  listProjects: () => call<{ projects: Project[] }>("/wevideo/projects").then((r) => r.projects),
  createProject: (title: string) => call<Project>("/wevideo/projects", { method: "POST", body: json({ title }) }),
  getProject: (id: string) => call<Project>(`/wevideo/projects/${encodeURIComponent(id)}`),
  updateProject: (id: string, patch: Partial<Pick<Project, "title" | "clips" | "resolution">> & { timelineXml?: string | null }) =>
    call<Project>(`/wevideo/projects/${encodeURIComponent(id)}`, { method: "PUT", body: json(patch) }),
  deleteProject: (id: string) => call(`/wevideo/projects/${encodeURIComponent(id)}`, { method: "DELETE" }),
  render: (id: string, opts: { resolution?: string; fps?: number }) =>
    call<Render>(`/wevideo/projects/${encodeURIComponent(id)}/render`, { method: "POST", body: json(opts) }),
  getRender: (id: string, jobId: string) =>
    call<Render>(`/wevideo/projects/${encodeURIComponent(id)}/renders/${encodeURIComponent(jobId)}`),

  listMedia: () => call<{ media: MediaItem[] }>("/wevideo/media").then((r) => r.media),
  uploadUrl: (filename: string, contentType: string, size: number) =>
    call<{ mediaId: string; uploadUrl: string; headers: Record<string, string> }>("/wevideo/media/upload-url", {
      method: "POST",
      body: json({ filename, contentType, size }),
    }),
  completeUpload: (mediaId: string) =>
    call<MediaItem>(`/wevideo/media/${encodeURIComponent(mediaId)}/complete`, { method: "POST" }),
  deleteMedia: (mediaId: string) => call(`/wevideo/media/${encodeURIComponent(mediaId)}`, { method: "DELETE" }),

  embedSession: () => call<{ loginUrl: string; editorUrl: string }>("/wevideo/embed/session", { method: "POST" }),
};

/** Signed into every upload URL; S3 rejects the PUT (403) unless it is sent verbatim. */
export const PENDING_TAGGING_HEADER = "x-amz-tagging";
export const PENDING_TAGGING_VALUE = "wevideo-state=pending";

/**
 * PUT a file to a presigned S3 URL with progress (fetch has no upload progress).
 * Sends every header the API returned (Content-Type + x-amz-tagging), and always
 * the pending tag, which lets the bucket expire uploads that never complete.
 */
export function putWithProgress(
  url: string,
  file: File,
  headers: Record<string, string>,
  onProgress: (pct: number) => void
): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", url);
    const all: Record<string, string> = { [PENDING_TAGGING_HEADER]: PENDING_TAGGING_VALUE, ...headers };
    Object.entries(all).forEach(([k, v]) => xhr.setRequestHeader(k, v));
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => (xhr.status >= 200 && xhr.status < 300 ? resolve() : reject(new Error(`Upload failed (${xhr.status})`)));
    xhr.onerror = () => reject(new Error("Upload failed (network error)"));
    xhr.send(file);
  });
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}
