import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useAuth, canAccessContent } from "../../shell/AuthContext";
import ContentNav from "./ContentNav";
import {
  ApiError,
  Draft,
  IGAccount,
  Idea,
  IdeaDetail,
  IdeaStatus,
  Integrations,
  MEDIA_TYPES,
  confirmMedia,
  createIdea,
  generateIdea,
  getIdeaDetail,
  getIntegrations,
  listAccounts,
  listIdeas,
  requestMediaUpload,
  uploadToPresigned,
} from "./api";

const inputCls =
  "rounded-md border border-border-hover bg-surface-3 px-3 py-2 text-sm text-text-primary placeholder-text-tertiary w-full";
const labelCls = "block text-xs font-medium text-text-secondary mb-1";
const primaryBtn =
  "rounded-md bg-accent-500 px-4 py-2 text-sm font-medium text-white hover:bg-accent-600 disabled:opacity-50";
const secondaryBtn =
  "rounded-md border border-border-hover bg-surface-3 px-4 py-2 text-sm text-text-primary hover:bg-surface-3/80 disabled:opacity-50";
const badgeCls = "rounded px-2 py-0.5 text-xs";
const linkCls = "text-accent-500 hover:underline break-all";

const MAX_TITLE = 200;
const MAX_NOTES = 4000;
const MAX_LINKS = 20;
const POLL_MS = 15_000;

function errorText(e: unknown): string {
  if (e instanceof ApiError && e.errors?.length) return e.errors.join(" ");
  return e instanceof Error ? e.message : String(e);
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function formatBytes(n: number): string {
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
}

const STATUS_LABEL: Record<IdeaStatus, string> = {
  idea: "Idea",
  generating: "Generating",
  pending_approval: "Pending approval",
  approved: "Approved",
  rejected: "Rejected",
  scheduled: "Scheduled",
  published: "Published",
  failed: "Failed",
};

function statusClass(status: string): string {
  switch (status) {
    case "generating":
      return "bg-accent-500/10 text-accent-500";
    case "pending_approval":
      return "bg-warning/10 text-warning";
    case "approved":
    case "scheduled":
    case "published":
      return "bg-success/10 text-success";
    case "failed":
      return "bg-danger/10 text-danger";
    case "rejected":
      return "bg-surface-3 text-text-tertiary";
    default:
      return "bg-surface-3 text-text-secondary";
  }
}

const StatusBadge: React.FC<{ status: string }> = ({ status }) => (
  <span className={`${badgeCls} ${statusClass(status)}`}>{STATUS_LABEL[status as IdeaStatus] ?? status}</span>
);

function hasScriptPack(idea: Idea): boolean {
  return !!idea.scriptPack && typeof idea.scriptPack === "object" && Object.keys(idea.scriptPack).length > 0;
}

/** Some browsers leave File.type empty (notably .mov on some platforms); fall back to the extension. */
const EXT_TYPES: Record<string, string> = {
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  png: "image/png",
  webp: "image/webp",
  mp4: "video/mp4",
  mov: "video/quicktime",
};

function mediaContentType(file: File): string {
  if (file.type) return file.type;
  const ext = file.name.split(".").pop()?.toLowerCase() ?? "";
  return EXT_TYPES[ext] ?? "";
}

/* ── Create-idea form ─────────────────────────────────────────────── */

interface CreateIdeaFormProps {
  accounts: IGAccount[];
  defaultAccountId: string;
  onCreated: (idea: Idea) => void;
  onCancel: () => void;
}

const CreateIdeaForm: React.FC<CreateIdeaFormProps> = ({ accounts, defaultAccountId, onCreated, onCancel }) => {
  const uid = useId();
  const [accountId, setAccountId] = useState(defaultAccountId || accounts[0]?.accountId || "");
  const [title, setTitle] = useState("");
  const [notes, setNotes] = useState("");
  const [linksText, setLinksText] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    const links = linksText
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean);
    const problems: string[] = [];
    if (!accountId) problems.push("Choose an account.");
    if (!title.trim()) problems.push("Title is required.");
    if (links.length > MAX_LINKS) problems.push(`At most ${MAX_LINKS} links.`);
    for (const l of links) {
      let ok = false;
      try {
        ok = new URL(l).protocol === "https:";
      } catch {
        ok = false;
      }
      if (!ok) problems.push(`Not an https URL: ${l}`);
    }
    if (problems.length) {
      setError(problems.join(" "));
      return;
    }
    setSaving(true);
    try {
      const idea = await createIdea({ accountId, title: title.trim(), notes, links });
      onCreated(idea);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <div>
          <label className={labelCls} htmlFor={`${uid}-acct`}>Account *</label>
          <select
            id={`${uid}-acct`}
            className={inputCls}
            value={accountId}
            onChange={(e) => setAccountId(e.target.value)}
            required
          >
            {accounts.map((a) => (
              <option key={a.accountId} value={a.accountId}>
                @{a.handle}
              </option>
            ))}
          </select>
        </div>
        <div>
          <label className={labelCls} htmlFor={`${uid}-title`}>Title *</label>
          <input
            id={`${uid}-title`}
            className={inputCls}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            maxLength={MAX_TITLE}
            required
          />
        </div>
      </div>
      <div>
        <label className={labelCls} htmlFor={`${uid}-notes`}>Notes</label>
        <textarea
          id={`${uid}-notes`}
          className={inputCls}
          rows={4}
          maxLength={MAX_NOTES}
          value={notes}
          onChange={(e) => setNotes(e.target.value)}
          placeholder="What the post should say, angle, call to action…"
        />
      </div>
      <div>
        <label className={labelCls} htmlFor={`${uid}-links`}>Links (https, one per line, up to {MAX_LINKS})</label>
        <textarea
          id={`${uid}-links`}
          className={inputCls}
          rows={3}
          value={linksText}
          onChange={(e) => setLinksText(e.target.value)}
          placeholder="https://…"
        />
      </div>
      {error && (
        <p className="text-sm text-danger" role="alert">
          {error}
        </p>
      )}
      <div className="flex gap-2">
        <button type="submit" className={primaryBtn} disabled={saving}>
          {saving ? "Creating…" : "Create idea"}
        </button>
        <button type="button" className={secondaryBtn} onClick={onCancel} disabled={saving}>
          Cancel
        </button>
      </div>
    </form>
  );
};

/* ── Media uploader ───────────────────────────────────────────────── */

interface UploadItem {
  key: string;
  name: string;
  state: "queued" | "uploading" | "confirming" | "done" | "error";
  progress: number;
  message?: string;
}

const MediaUploader: React.FC<{ ideaId: string; onUploaded: () => void }> = ({ ideaId, onUploaded }) => {
  const uid = useId();
  // Always mounted (CLAUDE.md gotcha #4): the change handler reads it to reset the picker.
  const fileRef = useRef<HTMLInputElement>(null);
  const [source, setSource] = useState<"owner" | "gemini">("owner");
  const [aiGenerated, setAiGenerated] = useState(false);
  const [description, setDescription] = useState("");
  const [items, setItems] = useState<UploadItem[]>([]);
  const [busy, setBusy] = useState(false);

  const isAi = source === "gemini" ? true : aiGenerated;

  const patch = (key: string, p: Partial<UploadItem>) =>
    setItems((prev) => prev.map((it) => (it.key === key ? { ...it, ...p } : it)));

  const onPick = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? []);
    if (fileRef.current) fileRef.current.value = "";
    if (!files.length) return;

    const batch = files.map((f, i) => {
      const contentType = mediaContentType(f);
      const rule = MEDIA_TYPES[contentType];
      const item: UploadItem = { key: `${Date.now()}-${i}-${f.name}`, name: f.name, state: "queued", progress: 0 };
      if (!rule) {
        item.state = "error";
        item.message = `Unsupported type${contentType ? ` (${contentType})` : ""}. Use JPEG, PNG, WebP, MP4 or MOV.`;
      } else if (f.size <= 0) {
        item.state = "error";
        item.message = "File is empty.";
      } else if (f.size > rule.maxBytes) {
        item.state = "error";
        item.message = `Too large (${formatBytes(f.size)}); max ${formatBytes(rule.maxBytes)} for ${rule.kind}s.`;
      }
      return { file: f, contentType, item };
    });
    setItems((prev) => [...batch.map((b) => b.item), ...prev]);

    const meta = { source, isAiGenerated: isAi, description: description.trim() };
    const todo = batch.filter((b) => b.item.state === "queued");
    if (!todo.length) return;
    setBusy(true);
    let anyDone = false;
    for (const { file, contentType, item } of todo) {
      try {
        patch(item.key, { state: "uploading", progress: 0 });
        const { mediaId, upload } = await requestMediaUpload(ideaId, {
          contentType,
          size: file.size,
          filename: file.name,
          ...meta,
        });
        await uploadToPresigned(upload, file, (f) => patch(item.key, { progress: f }));
        patch(item.key, { state: "confirming", progress: 1 });
        const res = await confirmMedia(ideaId, mediaId);
        anyDone = true;
        patch(item.key, {
          state: "done",
          message: res.generationQueued ? "Uploaded. Generation queued." : "Uploaded.",
        });
      } catch (err) {
        patch(item.key, { state: "error", message: errorText(err) });
      }
    }
    setBusy(false);
    if (anyDone) onUploaded();
  };

  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-3">
        <div>
          <label className={labelCls} htmlFor={`${uid}-src`}>Source</label>
          <select
            id={`${uid}-src`}
            className={inputCls}
            value={source}
            onChange={(e) => setSource(e.target.value as "owner" | "gemini")}
            disabled={busy}
          >
            <option value="owner">My own photo/video</option>
            <option value="gemini">Made in Gemini</option>
          </select>
        </div>
        <div className="sm:col-span-2">
          <label className={labelCls} htmlFor={`${uid}-desc`}>Description (applies to this batch)</label>
          <input
            id={`${uid}-desc`}
            className={inputCls}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            maxLength={1000}
            placeholder="What's in the shot"
            disabled={busy}
          />
        </div>
      </div>
      <label className="flex items-center gap-2 text-sm text-text-primary">
        <input
          type="checkbox"
          checked={isAi}
          disabled={busy || source === "gemini"}
          onChange={(e) => setAiGenerated(e.target.checked)}
        />
        AI-generated{source === "gemini" ? " (always on for Gemini)" : ""}
      </label>
      <div>
        <label className={labelCls} htmlFor={`${uid}-file`}>
          Add media (JPEG/PNG/WebP up to 25 MB, MP4/MOV up to 300 MB)
        </label>
        <input
          id={`${uid}-file`}
          ref={fileRef}
          type="file"
          multiple
          accept={Object.keys(MEDIA_TYPES).join(",")}
          onChange={(e) => void onPick(e)}
          disabled={busy}
          className="block w-full text-sm text-text-secondary file:mr-3 file:rounded-md file:border file:border-border-hover file:bg-surface-3 file:px-3 file:py-1.5 file:text-sm file:text-text-primary"
        />
      </div>
      {items.length > 0 && (
        <ul className="space-y-1 text-xs">
          {items.map((it) => (
            <li key={it.key} className="rounded-md border border-border-hover bg-surface-3 px-3 py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="truncate text-text-primary">{it.name}</span>
                <span
                  className={
                    it.state === "error" ? "text-danger" : it.state === "done" ? "text-success" : "text-text-secondary"
                  }
                >
                  {it.state === "uploading"
                    ? `Uploading ${Math.round(it.progress * 100)}%`
                    : it.state === "confirming"
                      ? "Confirming…"
                      : it.state === "queued"
                        ? "Queued"
                        : it.state === "done"
                          ? "Done"
                          : "Error"}
                </span>
              </div>
              {(it.state === "uploading" || it.state === "confirming") && (
                <div className="mt-1 h-1 w-full overflow-hidden rounded bg-surface-2">
                  <div className="h-1 bg-accent-500" style={{ width: `${Math.round(it.progress * 100)}%` }} />
                </div>
              )}
              {it.message && (
                <p className={`mt-1 ${it.state === "error" ? "text-danger" : "text-text-secondary"}`}>{it.message}</p>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
};

/* ── Drafts ───────────────────────────────────────────────────────── */

function isVideoKey(key: string | undefined, format: Draft["format"]): boolean {
  const k = (key ?? "").toLowerCase().split("?")[0];
  if (/\.(mp4|mov)$/.test(k)) return true;
  if (/\.(jpe?g|png|webp)$/.test(k)) return false;
  return format === "REELS";
}

const DraftCard: React.FC<{ draft: Draft }> = ({ draft }) => (
  <div className="rounded-md border border-border-hover bg-surface-3 p-3 space-y-2">
    <div className="flex flex-wrap items-center gap-2">
      <span className={`${badgeCls} bg-surface-2 text-text-primary font-medium`}>{draft.format}</span>
      <StatusBadge status={draft.status} />
      {draft.is_ai_generated && <span className={`${badgeCls} bg-warning/10 text-warning`}>AI-generated</span>}
      {draft.width && draft.height ? (
        <span className="text-xs text-text-tertiary">
          {draft.width}×{draft.height}
          {draft.durationSec ? ` · ${Math.round(draft.durationSec)}s` : ""}
        </span>
      ) : null}
      <span className="text-xs text-text-tertiary">{formatDate(draft.createdAt)}</span>
    </div>
    {draft.failureReason && <p className="text-sm text-danger">{draft.failureReason}</p>}
    {draft.warnings?.length > 0 && (
      <ul className="list-disc pl-5 text-xs text-warning">
        {draft.warnings.map((w, i) => (
          <li key={i}>{w}</li>
        ))}
      </ul>
    )}
    {(draft.mediaUrls ?? []).some(Boolean) && (
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
        {draft.mediaUrls.map((url, i) =>
          url ? (
            isVideoKey(draft.mediaKeys?.[i], draft.format) ? (
              <video
                key={i}
                src={url}
                controls
                preload="metadata"
                playsInline
                className="col-span-2 w-full max-h-96 rounded bg-black sm:col-span-1"
              />
            ) : (
              <img key={i} src={url} alt={`${draft.format} ${i + 1}`} className="w-full rounded object-cover" loading="lazy" />
            )
          ) : (
            <div key={i} className="flex items-center justify-center rounded bg-surface-2 p-4 text-xs text-text-tertiary">
              No preview
            </div>
          ),
        )}
      </div>
    )}
    {draft.caption && <p className="whitespace-pre-wrap text-sm text-text-primary">{draft.caption}</p>}
    {draft.hashtags?.length > 0 && (
      <p className="text-xs text-text-secondary">
        {draft.hashtags.map((h) => (h.startsWith("#") ? h : `#${h}`)).join(" ")}
      </p>
    )}
    {draft.brollAttribution?.length > 0 && (
      <ul className="space-y-0.5 text-xs text-text-tertiary">
        {draft.brollAttribution.map((a, i) => (
          <li key={i}>
            Video by{" "}
            {a.photographerUrl ? (
              <a href={a.photographerUrl} target="_blank" rel="noopener noreferrer" className={linkCls}>
                {a.photographer || "unknown"}
              </a>
            ) : (
              a.photographer || "unknown"
            )}{" "}
            on{" "}
            {a.sourceUrl ? (
              <a href={a.sourceUrl} target="_blank" rel="noopener noreferrer" className={linkCls}>
                {a.provider === "pexels" ? "Pexels" : a.provider || "Pexels"}
              </a>
            ) : a.provider === "pexels" ? (
              "Pexels"
            ) : (
              a.provider
            )}
          </li>
        ))}
      </ul>
    )}
  </div>
);

/* ── Idea detail panel ────────────────────────────────────────────── */

interface DetailProps {
  ideaId: string;
  refreshTick: number;
  onChanged: () => void;
  onClose: () => void;
}

const IdeaDetailPanel: React.FC<DetailProps> = ({ ideaId, refreshTick, onChanged, onClose }) => {
  const [detail, setDetail] = useState<IdeaDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [genBusy, setGenBusy] = useState(false);
  const [genError, setGenError] = useState<string | null>(null);
  const [genNotice, setGenNotice] = useState<string | null>(null);

  const load = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      setError(null);
      try {
        setDetail(await getIdeaDetail(ideaId));
      } catch (e) {
        setError(errorText(e));
      } finally {
        setLoading(false);
      }
    },
    [ideaId],
  );

  useEffect(() => {
    void load(refreshTick > 0);
  }, [load, refreshTick]);

  const status = detail?.idea.status;
  useEffect(() => {
    if (status !== "generating") return;
    const t = window.setInterval(() => {
      void (async () => {
        try {
          const d = await getIdeaDetail(ideaId);
          setDetail(d);
          if (d.idea.status !== "generating") onChanged();
        } catch {
          /* keep the last good view; the Refresh button surfaces errors */
        }
      })();
    }, POLL_MS);
    return () => window.clearInterval(t);
  }, [status, ideaId, onChanged]);

  const runGenerate = async () => {
    setGenBusy(true);
    setGenError(null);
    setGenNotice(null);
    try {
      await generateIdea(ideaId);
      setGenNotice("Generation queued.");
      // Reload rather than splice in r.idea: the generate response has no presigned media URLs.
      void load(true);
      onChanged();
    } catch (e) {
      setGenError(errorText(e));
    } finally {
      setGenBusy(false);
    }
  };

  if (loading && !detail) return <p className="text-text-secondary">Loading idea…</p>;
  if (!detail) {
    return (
      <div className="space-y-2">
        <div className="rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger" role="alert">
          {error ?? "Idea not found."}
        </div>
        <button type="button" className={secondaryBtn} onClick={onClose}>
          Close
        </button>
      </div>
    );
  }

  const { idea, account, drafts } = detail;
  const scriptReady = hasScriptPack(idea);
  const canShowGenerate = ["idea", "failed", "rejected", "generating"].includes(idea.status);
  const genLabel = idea.status === "idea" ? "Generate now" : "Regenerate";

  const byAttempt = new Map<number, Draft[]>();
  for (const d of drafts) {
    const list = byAttempt.get(d.attempt) ?? [];
    list.push(d);
    byAttempt.set(d.attempt, list);
  }
  const attempts = Array.from(byAttempt.keys()).sort((a, b) => b - a);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="text-lg font-semibold text-text-primary break-words">{idea.title}</h2>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs">
            <StatusBadge status={idea.status} />
            {account && <span className="text-text-secondary">@{account.handle}</span>}
            {idea.origin === "drive" && <span className={`${badgeCls} bg-surface-3 text-text-secondary`}>From Drive</span>}
            <span className="text-text-tertiary">Attempt {idea.generateAttempt ?? 0}</span>
            <span className="text-text-tertiary">Updated {formatDate(idea.updatedAt)}</span>
          </div>
        </div>
        <div className="flex gap-2">
          <button type="button" className={secondaryBtn} onClick={() => void load(true)} disabled={loading}>
            Refresh
          </button>
          <button type="button" className={secondaryBtn} onClick={onClose}>
            Close
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger" role="alert">
          {error}
        </div>
      )}

      {idea.status === "failed" && idea.failureReason && (
        <div className="rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger">
          {idea.failureReason}
        </div>
      )}
      {idea.awaitingSonovid && (
        <div className="rounded-md border border-warning bg-warning/10 px-4 py-2 text-sm text-warning">
          Waiting for the Sonovid clip to be uploaded before this idea can be generated.
        </div>
      )}
      {idea.warnings && idea.warnings.length > 0 && (
        <ul className="list-disc rounded-md border border-warning bg-warning/10 py-2 pl-8 pr-4 text-sm text-warning">
          {idea.warnings.map((w, i) => (
            <li key={i}>{w}</li>
          ))}
        </ul>
      )}

      {idea.notes && <p className="whitespace-pre-wrap text-sm text-text-primary">{idea.notes}</p>}
      {idea.links?.length > 0 && (
        <ul className="space-y-0.5 text-sm">
          {idea.links.map((l) => (
            <li key={l}>
              <a href={l} target="_blank" rel="noopener noreferrer" className={linkCls}>
                {l}
              </a>
            </li>
          ))}
        </ul>
      )}

      {canShowGenerate && (
        <div className="space-y-1">
          <button type="button" className={primaryBtn} onClick={() => void runGenerate()} disabled={genBusy || !scriptReady}>
            {genBusy ? "Queuing…" : genLabel}
          </button>
          {!scriptReady && (
            <p className="text-xs text-text-tertiary">
              Waiting for a script pack (submitted by the script routine via the machine API)
            </p>
          )}
          {genError && (
            <p className="text-sm text-danger" role="alert">
              {genError}
            </p>
          )}
          {genNotice && !genError && <p className="text-sm text-text-secondary">{genNotice}</p>}
        </div>
      )}

      <section className="space-y-2">
        <h3 className="text-sm font-semibold text-text-secondary">Media ({idea.media?.length ?? 0})</h3>
        {idea.media?.length ? (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            {idea.media.map((m) => (
              <figure key={m.mediaId} className="space-y-1 rounded-md border border-border-hover bg-surface-3 p-2">
                {m.url ? (
                  m.kind === "video" ? (
                    <video src={m.url} controls preload="metadata" playsInline muted className="w-full rounded bg-black" />
                  ) : (
                    <img src={m.url} alt={m.description || m.filename} className="w-full rounded object-cover" loading="lazy" />
                  )
                ) : (
                  <div className="flex h-24 items-center justify-center rounded bg-surface-2 text-xs text-text-tertiary">
                    No preview
                  </div>
                )}
                <figcaption className="space-y-1 text-xs">
                  <p className="truncate text-text-primary" title={m.filename}>
                    {m.filename || m.mediaId}
                  </p>
                  <div className="flex flex-wrap gap-1">
                    <span className={`${badgeCls} bg-surface-2 text-text-secondary`}>{m.source}</span>
                    {m.isAiGenerated && <span className={`${badgeCls} bg-warning/10 text-warning`}>AI</span>}
                    <span className="text-text-tertiary">{formatBytes(m.size)}</span>
                  </div>
                  {m.description && <p className="text-text-secondary">{m.description}</p>}
                </figcaption>
              </figure>
            ))}
          </div>
        ) : (
          <p className="text-sm text-text-tertiary">No media yet.</p>
        )}
        <div className="rounded-md border border-border-hover bg-surface-2 p-3">
          <MediaUploader
            key={idea.ideaId}
            ideaId={idea.ideaId}
            onUploaded={() => {
              void load(true);
              onChanged();
            }}
          />
        </div>
      </section>

      <section className="space-y-2">
        <h3 className="text-sm font-semibold text-text-secondary">Script pack</h3>
        {scriptReady ? (
          <details className="rounded-md border border-border-hover bg-surface-3 p-2">
            <summary className="cursor-pointer text-sm text-text-primary">Show script pack (read-only)</summary>
            <pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs text-text-secondary">
              {JSON.stringify(idea.scriptPack, null, 2)}
            </pre>
          </details>
        ) : (
          <p className="text-sm text-text-tertiary">No script pack yet.</p>
        )}
      </section>

      <section className="space-y-3">
        <h3 className="text-sm font-semibold text-text-secondary">Drafts ({drafts.length})</h3>
        {attempts.length === 0 ? (
          <p className="text-sm text-text-tertiary">No drafts yet.</p>
        ) : (
          attempts.map((attempt) => (
            <div key={attempt} className="space-y-2">
              <p className="text-xs font-medium uppercase tracking-wide text-text-tertiary">Attempt {attempt}</p>
              {(byAttempt.get(attempt) ?? [])
                .slice()
                .sort((a, b) => (a.createdAt < b.createdAt ? -1 : a.createdAt > b.createdAt ? 1 : 0))
                .map((d) => (
                  <DraftCard key={d.draftId} draft={d} />
                ))}
            </div>
          ))
        )}
      </section>
    </div>
  );
};

/* ── Page ─────────────────────────────────────────────────────────── */

const ContentIdeasPage: React.FC = () => {
  const { user } = useAuth();
  const canAccess = canAccessContent(user);
  const uid = useId();

  const [accounts, setAccounts] = useState<IGAccount[]>([]);
  const [accountsLoaded, setAccountsLoaded] = useState(false);
  const [accountFilter, setAccountFilter] = useState("");
  const [ideas, setIdeas] = useState<Idea[]>([]);
  const [integrations, setIntegrations] = useState<Integrations | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  useEffect(() => {
    if (!canAccess) return;
    void (async () => {
      try {
        setAccounts(await listAccounts());
      } catch (e) {
        setError(errorText(e));
      } finally {
        setAccountsLoaded(true);
      }
    })();
    // Integrations status is informational only; a failure here shouldn't block the page.
    getIntegrations()
      .then(setIntegrations)
      .catch(() => setIntegrations(null));
  }, [canAccess]);

  const loadIdeas = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      setError(null);
      try {
        setIdeas(await listIdeas(accountFilter || undefined));
      } catch (e) {
        setError(errorText(e));
      } finally {
        setLoading(false);
      }
    },
    [accountFilter],
  );

  useEffect(() => {
    if (canAccess) void loadIdeas();
  }, [canAccess, loadIdeas]);

  const onDetailChanged = useCallback(() => {
    void loadIdeas(true);
  }, [loadIdeas]);

  if (!user) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio</h1>
        <p className="text-text-secondary">Sign in to manage your content ideas.</p>
      </div>
    );
  }
  if (!canAccess) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio</h1>
        <p className="text-text-secondary">
          You need to be in the Content group to access this section. Contact an admin to be added.
        </p>
      </div>
    );
  }

  const handleById = new Map(accounts.map((a) => [a.accountId, a.handle]));
  const driveAccounts = (accountFilter ? accounts.filter((a) => a.accountId === accountFilter) : accounts).filter(
    (a) => !!a.driveFolderId,
  );
  const driveMissing = driveAccounts.length > 0 && integrations?.googleDrive.configured === false;

  return (
    <div className="space-y-6">
      <ContentNav />
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio · Ideas</h1>
          <p className="text-text-secondary mt-1">Post ideas, their media, and the drafts generated from them.</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className={secondaryBtn}
            onClick={() => {
              void loadIdeas(true);
              setRefreshTick((n) => n + 1);
            }}
            disabled={loading}
          >
            Refresh
          </button>
          {!creating && (
            <button
              type="button"
              className={primaryBtn}
              onClick={() => setCreating(true)}
              disabled={accounts.length === 0}
            >
              + New idea
            </button>
          )}
        </div>
      </div>

      <div className="flex flex-wrap items-end gap-3">
        <div className="w-full sm:w-72">
          <label className={labelCls} htmlFor={`${uid}-filter`}>Account</label>
          <select
            id={`${uid}-filter`}
            className={inputCls}
            value={accountFilter}
            onChange={(e) => setAccountFilter(e.target.value)}
          >
            <option value="">All accounts</option>
            {accounts.map((a) => (
              <option key={a.accountId} value={a.accountId}>
                @{a.handle}
              </option>
            ))}
          </select>
        </div>
        {driveMissing && integrations && (
          <p className="text-sm text-warning">
            Google Drive: not configured. Drive folder polling won't run until the{" "}
            <code className="text-xs">{integrations.googleDrive.param}</code> SSM parameter exists.
          </p>
        )}
      </div>

      {error && (
        <div className="rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger" role="alert">
          {error}
        </div>
      )}
      {notice && !error && (
        <div className="rounded-md border border-border-hover bg-surface-2 px-4 py-2 text-sm text-text-secondary">
          {notice}
        </div>
      )}

      {accounts.length === 0 && accountsLoaded && (
        <p className="text-sm text-text-secondary">
          You need an account before you can add ideas.{" "}
          <Link to="/content/accounts" className={linkCls}>
            Add one on the Accounts page.
          </Link>
        </p>
      )}

      {creating && accounts.length > 0 && (
        <div className="rounded-lg border border-border-hover bg-surface-2 p-4">
          <h2 className="text-sm font-semibold text-text-secondary mb-3">New idea</h2>
          <CreateIdeaForm
            accounts={accounts}
            defaultAccountId={accountFilter}
            onCancel={() => setCreating(false)}
            onCreated={(idea) => {
              setCreating(false);
              setNotice(`Created "${idea.title}".`);
              setSelectedId(idea.ideaId);
              void loadIdeas(true);
            }}
          />
        </div>
      )}

      <div className="grid gap-4 lg:grid-cols-5">
        <div className="lg:col-span-2">
          {loading ? (
            <p className="text-text-secondary">Loading…</p>
          ) : ideas.length === 0 ? (
            <p className="text-text-secondary">No ideas yet.</p>
          ) : (
            <ul className="space-y-2">
              {ideas.map((idea) => {
                const selected = idea.ideaId === selectedId;
                return (
                  <li key={idea.ideaId}>
                    <button
                      type="button"
                      onClick={() => setSelectedId(selected ? null : idea.ideaId)}
                      aria-pressed={selected}
                      className={`w-full rounded-lg border p-3 text-left ${
                        selected ? "border-accent-500 bg-surface-3" : "border-border-hover bg-surface-2 hover:bg-surface-3"
                      }`}
                    >
                      <p className="font-medium text-text-primary break-words">{idea.title}</p>
                      <div className="mt-1 flex flex-wrap items-center gap-2 text-xs">
                        <StatusBadge status={idea.status} />
                        {!accountFilter && handleById.has(idea.accountId) && (
                          <span className="text-text-secondary">@{handleById.get(idea.accountId)}</span>
                        )}
                        <span className="text-text-tertiary">
                          {idea.media?.length ?? 0} media
                        </span>
                        {hasScriptPack(idea) ? (
                          <span className={`${badgeCls} bg-success/10 text-success`}>Script pack</span>
                        ) : (
                          <span className={`${badgeCls} bg-surface-3 text-text-tertiary`}>No script pack</span>
                        )}
                        {idea.origin === "drive" && (
                          <span className={`${badgeCls} bg-surface-3 text-text-secondary`}>Drive</span>
                        )}
                      </div>
                      {idea.status === "failed" && idea.failureReason && (
                        <p className="mt-1 text-xs text-danger">{idea.failureReason}</p>
                      )}
                      <p className="mt-1 text-xs text-text-tertiary">{formatDate(idea.createdAt)}</p>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
        <div className="lg:col-span-3">
          {selectedId ? (
            <div className="rounded-lg border border-border-hover bg-surface-2 p-4">
              <IdeaDetailPanel
                key={selectedId}
                ideaId={selectedId}
                refreshTick={refreshTick}
                onChanged={onDetailChanged}
                onClose={() => setSelectedId(null)}
              />
            </div>
          ) : (
            ideas.length > 0 && <p className="text-sm text-text-tertiary">Select an idea to see its media and drafts.</p>
          )}
        </div>
      </div>
    </div>
  );
};

export default ContentIdeasPage;
